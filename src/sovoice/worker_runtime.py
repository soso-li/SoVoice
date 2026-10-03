from __future__ import annotations

import base64
from functools import lru_cache
from io import BytesIO
import json
import os
import platform
import stat
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from enum import StrEnum
import tempfile
import wave
from copy import deepcopy
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
from http.client import HTTPException
from pathlib import Path
from threading import Event, RLock, Thread
from time import monotonic
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from . import __version__
from . import analysis_processing
from .secret_store import secret_store_manager
from .atomic_operations import AtomicOperationStore, MAX_ATOMIC_AUDIO_BYTES
from .asr import build_backend, prepare_subtitle_segments, write_srt
from .config import AppConfig
from .cosyvoice3_offline import (
    COSYVOICE3_OFFLINE_BACKEND,
    COSYVOICE3_OFFLINE_REVISION,
    cosyvoice3_speaker_candidate_result,
    cosyvoice3_voice_generation_result,
    cosyvoice3_voice_profile_result,
    offline_gate_passed,
)
from .cosyvoice3_realtime import (
    COSYVOICE3_REALTIME_REVISION,
    cosyvoice3_realtime_pcm_chunks,
    realtime_gate_passed,
)
from .direct import align_file_text, transcribe_file
from .file_relay import (
    FileRelayStore,
    MAX_RELAY_UPLOAD_BYTES,
    RELAY_RECOVERY_TTL_SECONDS,
    RelayConflictError,
    RelayForbiddenError,
)
from .media_workflow import MediaStore, WORKER_PROTOCOL_VERSION
from .pipeline import NoSpeechDetectedError, Pipeline
from .download.base import DownloadError
from .sqlite_connection import connect_sqlite
from .platform_captions import (
    PlatformCaption,
    PlatformCaptionProbeError,
    PlatformSourceUnavailableError,
    fetch_platform_caption,
    is_download_source_unavailable_error,
)
from .realtime_asr import MAX_SESSION_BYTES, RealtimeStore, SESSION_TIMEOUT_SECONDS
from .realtime_tts import (
    FAKE_REALTIME_TTS_REVISION,
    REALTIME_TTS_CAPABILITY,
    RealtimeTTSStore,
    fake_realtime_pcm_chunks,
)
from .subtitle_timeline import positive_float
from .voice_profiles import (
    VOICE_PROFILE_CAPABILITY,
    VoiceProfileStore,
)
from .voice_profile_relay import VOICE_RELAY_READY, prepare_voice_relay_lease
from .voice_profile_sources import VoiceSourceKind
from .voice_studio import (
    OFFLINE_TTS_CAPABILITY,
    VoiceStudioStore,
    fake_voice_generation_result,
)
from .work_scheduling import REALTIME_ASR, REALTIME_TTS, realtime_claim_order
from .voice_design import (
    VOICE_DESIGN_CAPABILITY,
    VOICE_DESIGN_PREVIEW_MAX_FRAMES,
    VOICE_DESIGN_PREVIEW_MIN_FRAMES,
    VoiceDesignStore,
    build_validation_prompt,
    parse_validation_output,
)


WORKER_HEARTBEAT_INTERVAL_SECONDS = 20.0
WORKER_POLL_INTERVAL_SECONDS = 1.0
WORKER_MAX_RECONNECT_SECONDS = 20.0
WORKER_RECOVERY_CLEANUP_INTERVAL_SECONDS = 60.0
MAX_WORKER_FAILURE_BODY_BYTES = 64 * 1024
MAX_WORKER_RESPONSE_BODY_BYTES = 256 * 1024 * 1024
_FAILURE_MESSAGE_TRUNCATION_MARKER = "\n...[truncated]"
MAX_VOICE_SOURCE_BYTES = 64 * 1024 * 1024
voice_source_urlopen = urlopen
QWEN_VOICE_DESIGN_MODEL = (
    "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit"
)
QWEN_VOICE_DESIGN_REVISION = "f90d617701d9f7f4ca499291e0b57f2b3c2fd2ee"


class RecoveredLeaseNamespace(StrEnum):
    ATOMIC = "atomic"
    MEDIA = "media"
    VOICE_PROFILE = "voice_profile"
    VOICE_GENERATION = "voice_generation"
    VOICE_DESIGN_VALIDATION = "voice_design_validation"
    VOICE_DESIGN_CANDIDATE = "voice_design_candidate"


RecoveredLeaseGroups = dict[RecoveredLeaseNamespace, list[str]]


@dataclass(frozen=True)
class _LeaseNamespaceConfig:
    registration: str
    enabled: bool
    claim: Callable[[str], dict[str, Any] | None] | None
    claim_priority: int
    process: Callable[[dict[str, Any]], None]


class TransientWorkerRequestError(RuntimeError):
    pass


class TerminalWorkerRequestError(RuntimeError):
    pass


def _is_sqlite_contention(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    name = str(getattr(error, "sqlite_errorname", "") or "")
    if isinstance(code, int):
        return code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    if name:
        return name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
    message = str(error).strip().lower()
    return message in {"database is busy", "database is locked"} or message.startswith(
        ("database table is locked", "database schema is locked")
    )


def _json_payload_bytes(
    payload: dict[str, Any],
    *,
    ensure_ascii: bool = False,
) -> bytes:
    return json.dumps(payload, ensure_ascii=ensure_ascii).encode("utf-8")


def _download_response_to_path(
    response: Any,
    destination: Path,
    *,
    max_bytes: int,
) -> None:
    try:
        declared = int(response.headers.get("Content-Length") or -1)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Hub download Content-Length is invalid") from exc
    if declared < 1 or declared > max_bytes:
        raise RuntimeError("Hub download exceeds size limit")
    total = 0
    try:
        with destination.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > declared:
                    raise RuntimeError("Hub download exceeded Content-Length")
                output.write(chunk)
        if total != declared:
            raise RuntimeError("Hub download ended before Content-Length")
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def _read_response_body(response: Any, *, max_bytes: int) -> bytes:
    body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise OSError("Hub response exceeds size limit")
    return body


def _json_safe_failure_message(message: str) -> str:
    return str(message).encode("utf-8", errors="backslashreplace").decode("utf-8")


def _worker_failure_payload(
    *,
    error_code: str,
    message: str,
    retryable: bool,
    execution_ms: int | None = None,
) -> dict[str, Any]:
    original_message = _json_safe_failure_message(message)
    payload: dict[str, Any] = {
        "error_code": error_code,
        "message": original_message,
        "retryable": retryable,
    }
    if execution_ms is not None:
        payload["execution_ms"] = execution_ms
    if (
        len(_json_payload_bytes(payload, ensure_ascii=True))
        < MAX_WORKER_FAILURE_BODY_BYTES
    ):
        return payload

    low = 0
    high = len(original_message)
    while low < high:
        midpoint = (low + high + 1) // 2
        payload["message"] = (
            original_message[:midpoint] + _FAILURE_MESSAGE_TRUNCATION_MARKER
        )
        if (
            len(_json_payload_bytes(payload, ensure_ascii=True))
            < MAX_WORKER_FAILURE_BODY_BYTES
        ):
            low = midpoint
        else:
            high = midpoint - 1
    payload["message"] = original_message[:low] + _FAILURE_MESSAGE_TRUNCATION_MARKER
    return payload


@dataclass(frozen=True)
class LocalAsrResult:
    main_transcript: str
    srt: str
    job_id: str
    media_duration_seconds: float | None = None
    title: str | None = None
    creator: str | None = None
    published_at: str | None = None
    download_provider: str | None = None
    transcript_metrics: dict[str, Any] | None = None


def build_worker_descriptor(
    config: AppConfig,
    *,
    worker_id: str,
    mode: str,
) -> dict[str, Any]:
    backend = build_backend(config.asr)
    capabilities = ["transcribe"]
    model_revision = str(
        getattr(backend, "model_revision", None)
        or getattr(backend, "model_name", None)
        or backend.name
    )
    aligner_revision = str(
        getattr(backend, "aligner_revision", None)
        or getattr(backend, "forced_aligner_name", None)
        or ""
    ).strip()
    model_revisions = {"transcribe": model_revision}
    if callable(getattr(backend, "align_text", None)) and aligner_revision:
        capabilities.append("align")
        model_revisions["align"] = aligner_revision
        capabilities.append("realtime_asr")
        model_revisions["realtime_asr"] = f"{model_revision}+{aligner_revision}"
        model_revisions["realtime_backend"] = backend.name
    if sys.platform == "darwin" and platform.machine() == "arm64":
        capabilities.append(VOICE_DESIGN_CAPABILITY)
        model_revisions[VOICE_DESIGN_CAPABILITY] = (
            f"{QWEN_VOICE_DESIGN_MODEL}@{QWEN_VOICE_DESIGN_REVISION}"
        )
    if backend.name == "fake":
        capabilities.append(VOICE_PROFILE_CAPABILITY)
        model_revisions[VOICE_PROFILE_CAPABILITY] = "fake-voice-profile-v1"
        capabilities.append(OFFLINE_TTS_CAPABILITY)
        model_revisions[OFFLINE_TTS_CAPABILITY] = "fake-tts-v1"
        capabilities.append(REALTIME_TTS_CAPABILITY)
        model_revisions[REALTIME_TTS_CAPABILITY] = FAKE_REALTIME_TTS_REVISION
    else:
        if offline_gate_passed(config.offline_tts.gate_report, worker_id):
            capabilities.append(VOICE_PROFILE_CAPABILITY)
            model_revisions[VOICE_PROFILE_CAPABILITY] = COSYVOICE3_OFFLINE_REVISION
            capabilities.append(OFFLINE_TTS_CAPABILITY)
            model_revisions[OFFLINE_TTS_CAPABILITY] = COSYVOICE3_OFFLINE_REVISION
        if realtime_gate_passed(
            config.realtime_tts.gate_report,
            worker_id,
        ):
            capabilities.append(REALTIME_TTS_CAPABILITY)
            model_revisions[REALTIME_TTS_CAPABILITY] = COSYVOICE3_REALTIME_REVISION
    slots = {
        "transcribe": 1,
        "realtime_asr": 1 if "realtime_asr" in capabilities else 0,
    }
    if VOICE_DESIGN_CAPABILITY in capabilities:
        slots[VOICE_DESIGN_CAPABILITY] = 1
    if VOICE_PROFILE_CAPABILITY in capabilities:
        slots[VOICE_PROFILE_CAPABILITY] = 1
    if OFFLINE_TTS_CAPABILITY in capabilities:
        slots[OFFLINE_TTS_CAPABILITY] = 1
    if REALTIME_TTS_CAPABILITY in capabilities:
        slots[REALTIME_TTS_CAPABILITY] = 1
    return {
        "worker_id": worker_id,
        "software_version": __version__,
        "protocol_version": WORKER_PROTOCOL_VERSION,
        "capabilities": capabilities,
        "model_revisions": model_revisions,
        "slots": slots,
        "mode": mode,
    }


def build_hub_analysis_descriptor(config: AppConfig) -> dict[str, Any]:
    capabilities: list[str] = []
    model_revisions: dict[str, str] = {}
    for provider in analysis_processing.configured_analysis_providers(
        config.analysis
    ).values():
        for model in provider.models:
            spec = provider.model(model)
            capabilities.append(spec.capability)
            model_revisions[spec.capability] = model
    return {
        "worker_id": "hub-analysis",
        "software_version": __version__,
        "protocol_version": WORKER_PROTOCOL_VERSION,
        "capabilities": capabilities,
        "model_revisions": model_revisions,
        "slots": {capability: 1 for capability in capabilities},
        "mode": "all_in_one",
    }


def process_pipeline_lease(
    pipeline: Pipeline,
    lease: dict[str, Any],
    *,
    asr_override: str | None = None,
) -> LocalAsrResult | PlatformCaption:
    input_payload = lease.get("input")
    if not isinstance(input_payload, dict):
        raise ValueError("worker lease input must be an object")
    url = str(input_payload.get("url") or "").strip()
    if not url:
        raise ValueError("worker lease input URL is missing")
    resolution = input_payload.get("resolution")
    force_local_asr = (
        isinstance(resolution, dict) and resolution.get("force_local_asr") is True
    )
    strategy_override = (
        "fixed_chunks"
        if isinstance(resolution, dict)
        and resolution.get("asr_strategy") == "fixed_chunks"
        else None
    )
    if not force_local_asr and not strategy_override:
        try:
            caption = fetch_platform_caption(
                url=url,
                platform=str(input_payload.get("platform") or ""),
                allow_automatic=False,
            )
        except PlatformSourceUnavailableError:
            raise
        except (OSError, UnicodeError, ValueError, PlatformCaptionProbeError):
            caption = None
        if caption is not None:
            return caption
    job: dict[str, Any] | None = None
    transient_store = getattr(pipeline, "store", None)
    transient_ids_before = {
        str(item["job_id"])
        for item in transient_store.list()
    } if hasattr(transient_store, "list") else set()
    pipeline_overrides: dict[str, str] = {}
    if asr_override:
        pipeline_overrides["asr_override"] = asr_override
    if strategy_override:
        pipeline_overrides["strategy_override"] = strategy_override
    try:
        if force_local_asr or strategy_override:
            job = pipeline.run(
                url,
                retain_transient=True,
                force_new=True,
                **pipeline_overrides,
            )
        else:
            job = pipeline.run(
                url,
                retain_transient=True,
                **pipeline_overrides,
            )
        if str(job.get("status") or "") != "completed":
            job = pipeline.resume(
                str(job["job_id"]),
                retain_transient=True,
                **pipeline_overrides,
            )
    except Exception as exc:
        if job is not None and hasattr(transient_store, "delete"):
            transient_store.delete(str(job["job_id"]))
        elif hasattr(transient_store, "list") and hasattr(transient_store, "delete"):
            for item in transient_store.list():
                transient_id = str(item["job_id"])
                if transient_id not in transient_ids_before:
                    transient_store.delete(transient_id)
        if is_download_source_unavailable_error(exc):
            raise PlatformSourceUnavailableError(str(exc)) from exc
        raise
    try:
        if str(job.get("status") or "") != "completed":
            raise RuntimeError(f"pipeline did not complete: {job.get('status')}")
        artifacts = job.get("artifacts")
        if not isinstance(artifacts, dict):
            raise FileNotFoundError("pipeline artifacts are missing")
        job_dir = pipeline.store.job_dir(job)
        transcript_path = job_dir / str(artifacts.get("transcript") or "")
        srt_path = job_dir / str(artifacts.get("srt") or "")
        if not transcript_path.is_file() or not srt_path.is_file():
            raise FileNotFoundError("pipeline transcript artifacts are missing")
        media_duration_seconds = positive_float(job.get("duration_sec"))
        if media_duration_seconds is None:
            raise ValueError("local ASR result has no verifiable media duration")
        source_metadata = (
            job.get("source_metadata")
            if isinstance(job.get("source_metadata"), dict)
            else {}
        )
        transcript_metrics = dict(job.get("asr_status") or {})
        step_times = dict(job.get("step_times") or {})
        if step_times:
            transcript_metrics["step_times"] = step_times
        main_transcript = transcript_path.read_text(encoding="utf-8")
        srt = srt_path.read_text(encoding="utf-8")
        if not main_transcript.strip() or not srt.strip():
            raise NoSpeechDetectedError("pipeline produced empty transcript artifacts")
        return LocalAsrResult(
            main_transcript=main_transcript,
            srt=srt,
            job_id=str(job["job_id"]),
            media_duration_seconds=media_duration_seconds,
            title=str(job.get("source_title") or "").strip() or None,
            creator=str(
                source_metadata.get("creator")
                or source_metadata.get("author")
                or source_metadata.get("uploader")
                or ""
            ).strip()
            or None,
            published_at=str(source_metadata.get("published_at") or "").strip()
            or None,
            download_provider=str(job.get("download_provider") or "").strip()
            or None,
            transcript_metrics=transcript_metrics or None,
        )
    except Exception:
        if hasattr(transient_store, "delete"):
            transient_store.delete(str(job["job_id"]))
        raise


class HubWorkerClient:
    def __init__(
        self,
        hub_url: str,
        credential: str | None = None,
        *,
        relay_temp_root: Path | None = None,
        relay_recovery_ttl_seconds: int = RELAY_RECOVERY_TTL_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.hub_url = str(hub_url or "").strip().rstrip("/")
        if not self.hub_url.startswith(("http://", "https://")):
            raise ValueError("hub URL must start with http:// or https://")
        self.credential = str(credential or "").strip()
        self._relay_lock = RLock()
        self._active_relay_sessions: set[str] = set()
        self.relay_temp_root = (relay_temp_root or Path(tempfile.gettempdir()) / "sovoice-worker-relay").resolve()
        self.relay_recovery_ttl_seconds = relay_recovery_ttl_seconds
        self.clock = clock or (lambda: datetime.now(UTC))
        self._voice_profile_capable = False
        self._slot_keys = ("transcribe", "realtime_asr")
        self.relay_recovery_index = self.relay_temp_root / "relay-recovery.json"
        with self._relay_lock:
            self.relay_temp_root.mkdir(parents=True, exist_ok=True)
            self._cleanup_orphaned_relay_temps(recover_in_use=True)

    def _cleanup_orphaned_relay_temps(self, *, recover_in_use: bool = False) -> None:
        with self._relay_lock:
            self._cleanup_orphaned_relay_temps_locked(recover_in_use=recover_in_use)

    def _cleanup_orphaned_relay_temps_locked(
        self, *, recover_in_use: bool
    ) -> None:
        records = self._relay_records()
        recovered = False
        for session_id, record in records.items():
            if str(record.get("status") or "") == "in_use":
                if recover_in_use or session_id not in self._active_relay_sessions:
                    record["status"] = "recovery_pending"
                    record["updated_at"] = self.clock().isoformat()
                    self._audit_relay("in_use_recovered", record)
                    recovered = True
        if recovered:
            self._write_relay_records(records)
        managed_paths = {
            str(record.get("path") or "")
            for record in records.values()
            if str(record.get("status") or "") != "cleaned"
        }
        now = self.clock()
        for session_id, record in records.items():
            expires = self._parse_time(str(record.get("recovery_expires_at") or ""))
            status = str(record.get("status") or "")
            if status in {"cleaned", "expired"}:
                self.cleanup_relay_temp(
                    self._managed_relay_directory(str(record.get("path") or "")),
                    session_id=session_id,
                    terminal_status=status,
                )
                continue
            if status in {
                "downloading", "downloaded", "recovery_pending", "cleanup_failed"
            } and expires is None:
                raise RuntimeError("worker relay recovery deadline is invalid")
            if status in {
                "downloading", "downloaded", "recovery_pending", "cleanup_failed"
            } and expires <= now:
                self.cleanup_relay_temp(
                    self._managed_relay_directory(str(record.get("path") or "")),
                    session_id=session_id,
                    terminal_status="expired",
                )
        for path in self.relay_temp_root.glob("sovoice-relay-*"):
            if not path.is_dir():
                continue
            if path.name not in managed_paths:
                self.cleanup_relay_temp(path)

    def run_relay_janitor(self) -> None:
        self._cleanup_orphaned_relay_temps(recover_in_use=False)

    def cleanup_relay_temp(
        self,
        path: Path,
        *,
        session_id: str | None = None,
        terminal_status: str = "cleaned",
    ) -> bool:
        with self._relay_lock:
            return self._cleanup_relay_temp_locked(
                path,
                session_id=session_id,
                terminal_status=terminal_status,
            )

    def _cleanup_relay_temp_locked(
        self,
        path: Path,
        *,
        session_id: str | None,
        terminal_status: str,
    ) -> bool:
        path = self._managed_relay_directory(path.name)
        event = "cleanup_completed"
        error: str | None = None
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            event = "cleanup_failed"
            error = str(exc.strerror or type(exc).__name__)
        record = {
            "event": event,
            "path": path.name,
            "terminal_status": terminal_status,
            "at": self.clock().isoformat(),
        }
        if session_id:
            record["session_id"] = session_id
        if error is not None:
            record["error"] = error
        with (self.relay_temp_root / "cleanup-audit.jsonl").open(
            "a", encoding="utf-8"
        ) as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        if session_id:
            self._active_relay_sessions.discard(session_id)
            records = self._relay_records()
            relay_record = records.get(session_id)
            if relay_record is not None:
                if error is None:
                    records.pop(session_id)
                else:
                    relay_record["status"] = "cleanup_failed"
                    relay_record["updated_at"] = self.clock().isoformat()
                    relay_record["cleanup_error"] = error
                self._write_relay_records(records)
        return error is None

    def retain_relay_temp(
        self,
        session_id: str,
        lease_id: str,
        path: Path,
        *,
        reason: str,
        hub_recovery_expires_at: str | None = None,
    ) -> None:
        with self._relay_lock:
            self._retain_relay_temp_locked(
                session_id,
                lease_id,
                path,
                reason=reason,
                hub_recovery_expires_at=hub_recovery_expires_at,
            )

    def _retain_relay_temp_locked(
        self,
        session_id: str,
        lease_id: str,
        path: Path,
        *,
        reason: str,
        hub_recovery_expires_at: str | None,
    ) -> None:
        records = self._relay_records()
        record = records.get(session_id)
        if record is None or str(record.get("path") or "") != path.parent.name:
            raise RuntimeError("relay recovery record is missing")
        deadline = self._recovery_deadline(
            str(record.get("recovery_expires_at") or ""),
            hub_recovery_expires_at,
        )
        record.update(
            {
                "lease_id": lease_id,
                "status": "recovery_pending",
                "reason": reason,
                "recovery_expires_at": deadline.isoformat(),
                "updated_at": self.clock().isoformat(),
            }
        )
        self._active_relay_sessions.discard(session_id)
        self._write_relay_records(records)
        self._audit_relay("recovery_retained", record)

    def reconcile_relay_recovery_deadline(
        self,
        session_id: str,
        path: Path,
        hub_recovery_expires_at: str,
    ) -> None:
        with self._relay_lock:
            self._reconcile_relay_recovery_deadline_locked(
                session_id, path, hub_recovery_expires_at
            )

    def _reconcile_relay_recovery_deadline_locked(
        self,
        session_id: str,
        path: Path,
        hub_recovery_expires_at: str,
    ) -> None:
        records = self._relay_records()
        record = records.get(session_id)
        if record is None or str(record.get("path") or "") != path.parent.name:
            raise RuntimeError("relay recovery record is missing")
        record["recovery_expires_at"] = self._recovery_deadline(
            str(record.get("recovery_expires_at") or ""),
            hub_recovery_expires_at,
        ).isoformat()
        record["updated_at"] = self.clock().isoformat()
        self._write_relay_records(records)
        self._audit_relay("recovery_deadline_reconciled", record)

    def complete_relay_temp(self, session_id: str, path: Path) -> None:
        self.cleanup_relay_temp(path.parent, session_id=session_id)

    def _relay_records(self) -> dict[str, dict[str, Any]]:
        with self._relay_lock:
            if not self.relay_recovery_index.exists():
                return {}
            try:
                payload = json.loads(self.relay_recovery_index.read_text(encoding="utf-8"))
                records = payload.get("records")
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                raise RuntimeError("worker relay recovery index is invalid") from exc
            if not isinstance(records, dict) or not all(
                isinstance(key, str) and isinstance(value, dict)
                for key, value in records.items()
            ):
                raise RuntimeError("worker relay recovery index is invalid")
            return records

    def _write_relay_records(self, records: dict[str, dict[str, Any]]) -> None:
        with self._relay_lock:
            temporary = self.relay_recovery_index.with_suffix(".tmp")
            temporary.write_text(
                json.dumps({"records": records}, ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )
            temporary.replace(self.relay_recovery_index)

    def _managed_relay_directory(self, name: str) -> Path:
        if not name.startswith("sovoice-relay-") or Path(name).name != name:
            raise RuntimeError("invalid managed relay path")
        return self.relay_temp_root / name

    def _managed_relay_file(self, record: dict[str, Any]) -> Path:
        filename = str(record.get("filename") or "")
        if not filename or Path(filename).name != filename:
            raise RuntimeError("invalid managed relay filename")
        return self._managed_relay_directory(str(record.get("path") or "")) / filename

    def _recovery_deadline(
        self,
        existing: str,
        hub_recovery_expires_at: str | None,
    ) -> datetime:
        deadlines = [
            self._parse_time(existing)
            or (self.clock() + timedelta(seconds=self.relay_recovery_ttl_seconds))
        ]
        if hub_recovery_expires_at:
            hub_deadline = self._parse_time(hub_recovery_expires_at)
            if hub_deadline is None:
                raise RuntimeError("Hub relay recovery deadline is invalid")
            deadlines.append(hub_deadline)
        return min(deadlines)

    @staticmethod
    def _parse_time(value: str) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def _audit_relay(self, event: str, record: dict[str, Any]) -> None:
        payload = {
            "event": event,
            "session_id": str(record.get("session_id") or ""),
            "lease_id": str(record.get("lease_id") or ""),
            "path": str(record.get("path") or ""),
            "at": self.clock().isoformat(),
        }
        with self._relay_lock:
            with (self.relay_temp_root / "cleanup-audit.jsonl").open(
                "a", encoding="utf-8"
            ) as handle:
                handle.write(json.dumps(payload, sort_keys=True) + "\n")

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        ensure_ascii: bool = False,
    ) -> dict[str, Any]:
        body = _json_payload_bytes(payload, ensure_ascii=ensure_ascii)
        headers = {"Content-Type": "application/json"}
        if self.credential:
            headers["Authorization"] = f"Bearer {self.credential}"
        request = Request(
            f"{self.hub_url}{path}",
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=30) as response:
                raw = _read_response_body(
                    response,
                    max_bytes=MAX_WORKER_RESPONSE_BODY_BYTES,
                ).decode("utf-8")
            response_payload = json.loads(raw)
        except HTTPError as exc:
            detail = str(exc)
            try:
                raw = _read_response_body(
                    exc,
                    max_bytes=MAX_WORKER_FAILURE_BODY_BYTES,
                ).decode("utf-8")
                error_payload = json.loads(raw)
                if isinstance(error_payload, dict):
                    detail = (
                        error_payload.get("detail")
                        or error_payload.get("error")
                        or raw
                        or str(exc)
                    )
                else:
                    detail = raw or str(exc)
            except Exception:  # noqa: BLE001
                pass
            error_type = (
                TransientWorkerRequestError
                if exc.code in {408, 425, 429} or 500 <= exc.code < 600
                else TerminalWorkerRequestError
            )
            raise error_type(
                f"Hub rejected worker request ({exc.code}): {detail}"
            ) from exc
        except (
            URLError,
            OSError,
            HTTPException,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ) as exc:
            raise TransientWorkerRequestError(
                f"Hub worker request failed: {exc}"
            ) from exc
        if not isinstance(response_payload, dict):
            raise TerminalWorkerRequestError(
                "Hub worker response must be a JSON object"
            )
        return response_payload

    def register(self, descriptor: dict[str, Any]) -> dict[str, Any]:
        self._voice_profile_capable = VOICE_PROFILE_CAPABILITY in descriptor.get(
            "capabilities", []
        )
        slots = descriptor.get("slots")
        if isinstance(slots, dict):
            self._slot_keys = tuple(str(key) for key in slots)
        return self._post("/api/workers/register", descriptor)

    def _heartbeat_slots(
        self, available: int, capability: str | None = None
    ) -> dict[str, int]:
        if capability is not None:
            return {capability: available}
        return {key: available for key in self._slot_keys}

    def claim_realtime(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime/claim", {}
        )
        operation = payload.get("operation")
        return operation if isinstance(operation, dict) else None

    def claim_realtime_tts(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime-tts/claim", {}
        )
        operation = payload.get("operation")
        return operation if isinstance(operation, dict) else None

    def claim_realtime_top_tier(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime-next/claim", {}
        )
        claim = payload.get("claim")
        return claim if isinstance(claim, dict) else None

    def push_realtime_tts_chunk(
        self, worker_id: str, operation: dict[str, Any], data: bytes
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime-tts/"
            f"{quote(str(operation['generation_id']), safe='')}/chunks",
            {
                "lease_id": operation["lease_id"],
                "audio_base64": base64.b64encode(data).decode("ascii"),
            },
        )

    def fetch_realtime_tts_reference(
        self, worker_id: str, operation: dict[str, Any], destination: Path
    ) -> None:
        path = (
            f"/api/workers/{quote(worker_id, safe='')}/realtime-tts/"
            f"{quote(str(operation['generation_id']), safe='')}/reference/"
            f"{quote(str(operation['lease_id']), safe='')}"
        )
        headers = (
            {"Authorization": f"Bearer {self.credential}"} if self.credential else {}
        )
        with urlopen(
            Request(f"{self.hub_url}{path}", headers=headers, method="GET"), timeout=30
        ) as response:
            _download_response_to_path(
                response,
                destination,
                max_bytes=MAX_VOICE_SOURCE_BYTES,
            )

    def complete_realtime_tts(
        self, worker_id: str, operation: dict[str, Any]
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime-tts/"
            f"{quote(str(operation['generation_id']), safe='')}/complete",
            {"lease_id": operation["lease_id"]},
        )

    def fail_realtime_tts(
        self, worker_id: str, operation: dict[str, Any], message: str
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime-tts/"
            f"{quote(str(operation['generation_id']), safe='')}/fail",
            {"lease_id": operation["lease_id"], "message": message},
        )

    def claim_atomic(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/atomic/claim", {}
        )
        operation = payload.get("operation")
        return operation if isinstance(operation, dict) else None

    def fetch_atomic_audio(
        self, worker_id: str, operation: dict[str, Any], destination: Path
    ) -> None:
        path = (
            f"/api/workers/{quote(worker_id, safe='')}/atomic/"
            f"{quote(str(operation['operation_id']), safe='')}/audio/"
            f"{quote(str(operation['lease_id']), safe='')}"
        )
        headers = (
            {"Authorization": f"Bearer {self.credential}"} if self.credential else {}
        )
        with urlopen(
            Request(f"{self.hub_url}{path}", headers=headers, method="GET"), timeout=30
        ) as response:
            _download_response_to_path(
                response,
                destination,
                max_bytes=MAX_ATOMIC_AUDIO_BYTES,
            )

    def complete_atomic(
        self, worker_id: str, operation: dict[str, Any], result: dict[str, Any]
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/atomic/{quote(str(operation['operation_id']), safe='')}/complete",
            {"lease_id": operation["lease_id"], "result": result},
        )

    def fail_atomic(
        self, worker_id: str, operation: dict[str, Any], message: str
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/atomic/{quote(str(operation['operation_id']), safe='')}/fail",
            {"lease_id": operation["lease_id"], "message": message},
        )

    def fetch_realtime_audio(
        self, worker_id: str, operation: dict[str, Any], destination: Path
    ) -> None:
        path = (
            f"/api/workers/{quote(worker_id, safe='')}/realtime/"
            f"{quote(str(operation['operation_id']), safe='')}/audio/"
            f"{quote(str(operation['lease_id']), safe='')}"
        )
        headers = {}
        if self.credential:
            headers["Authorization"] = f"Bearer {self.credential}"
        request = Request(f"{self.hub_url}{path}", headers=headers, method="GET")
        with urlopen(request, timeout=30) as response:
            _download_response_to_path(
                response,
                destination,
                max_bytes=MAX_SESSION_BYTES,
            )

    def complete_realtime(
        self, worker_id: str, operation: dict[str, Any], result: dict[str, Any]
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime/"
            f"{quote(str(operation['operation_id']), safe='')}/complete",
            {"lease_id": operation["lease_id"], "result": result},
        )

    def fail_realtime(
        self, worker_id: str, operation: dict[str, Any], message: str
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/realtime/"
            f"{quote(str(operation['operation_id']), safe='')}/fail",
            {"lease_id": operation["lease_id"], "message": message},
        )

    def claim(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/leases/claim",
            {},
        )
        lease = payload.get("lease")
        return lease if isinstance(lease, dict) else None

    def claim_voice_profile(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-profiles/claim",
            {},
        )
        lease = payload.get("lease")
        return lease if isinstance(lease, dict) else None

    def claim_voice_generation(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-generations/claim",
            {},
        )
        lease = payload.get("lease")
        return lease if isinstance(lease, dict) else None

    def fetch_voice_generation_reference(
        self, worker_id: str, lease: dict[str, Any], destination: Path
    ) -> None:
        path = (
            f"/api/workers/{quote(worker_id, safe='')}/voice-generations/"
            f"{quote(str(lease['generation_id']), safe='')}/reference/"
            f"{quote(str(lease['lease_id']), safe='')}"
        )
        headers = (
            {"Authorization": f"Bearer {self.credential}"} if self.credential else {}
        )
        with urlopen(
            Request(f"{self.hub_url}{path}", headers=headers, method="GET"), timeout=30
        ) as response:
            _download_response_to_path(
                response,
                destination,
                max_bytes=MAX_VOICE_SOURCE_BYTES,
            )

    def fetch_voice_generation_feature(
        self, worker_id: str, lease: dict[str, Any], destination: Path
    ) -> None:
        path = (
            f"/api/workers/{quote(worker_id, safe='')}/voice-generations/"
            f"{quote(str(lease['generation_id']), safe='')}/feature/"
            f"{quote(str(lease['lease_id']), safe='')}"
        )
        headers = (
            {"Authorization": f"Bearer {self.credential}"} if self.credential else {}
        )
        with urlopen(
            Request(f"{self.hub_url}{path}", headers=headers, method="GET"), timeout=30
        ) as response:
            _download_response_to_path(
                response,
                destination,
                max_bytes=MAX_VOICE_SOURCE_BYTES,
            )

    def claim_voice_design_validation(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-design-validations/claim",
            {},
        )
        lease = payload.get("lease")
        return lease if isinstance(lease, dict) else None

    def claim_voice_design_candidate(self, worker_id: str) -> dict[str, Any] | None:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-design/claim",
            {},
        )
        lease = payload.get("lease")
        return lease if isinstance(lease, dict) else None

    def complete_voice_design_validation(
        self, worker_id: str, lease_id: str, result: dict[str, str]
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-design-validations/"
            f"{quote(lease_id, safe='')}/complete",
            {"result": result},
        )

    def fail_voice_design_validation(
        self, worker_id: str, lease_id: str, reason: str
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-design-validations/"
            f"{quote(lease_id, safe='')}/fail",
            {"reason": reason},
        )

    def complete_voice_design_candidate(
        self, worker_id: str, lease_id: str, result: dict[str, Any]
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-design/"
            f"{quote(lease_id, safe='')}/complete",
            result,
        )

    def fail_voice_design_candidate(
        self, worker_id: str, lease_id: str, reason: str
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-design/"
            f"{quote(lease_id, safe='')}/fail",
            {"reason": reason},
        )

    def register_voice_local_file(
        self, worker_id: str, owner_id: str, path: Path
    ) -> dict[str, Any]:
        path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Worker-local voice file not found: {path}")
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-local-files",
            {
                "owner_id": owner_id,
                "path": str(path),
                "filename": path.name,
                "sha256": _sha256_path(path),
                "size": path.stat().st_size,
            },
        )
        handoff = payload.get("handoff")
        if not isinstance(handoff, dict) or "path" in handoff:
            raise RuntimeError("Hub voice local-file handoff response is invalid")
        return handoff

    def cancel_voice_local_file(self, worker_id: str, handoff_id: str) -> dict[str, Any]:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-local-files/"
            f"{quote(handoff_id, safe='')}/cancel",
            {},
        )
        handoff = payload.get("handoff")
        if not isinstance(handoff, dict) or "path" in handoff:
            raise RuntimeError("Hub voice local-file cancellation response is invalid")
        return handoff

    def heartbeat(
        self,
        worker_id: str,
        lease_ids: list[str],
        available: int,
        capability: str | None = None,
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            {
                "lease_ids": lease_ids,
                "slots": self._heartbeat_slots(available, capability),
            },
        )

    def heartbeat_realtime(self, worker_id: str, lease_id: str) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            {
                "lease_ids": [],
                "realtime_lease_ids": [lease_id],
                "slots": self._heartbeat_slots(0, REALTIME_ASR),
            },
        )

    def heartbeat_atomic(self, worker_id: str, lease_id: str) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            {
                "lease_ids": [],
                "atomic_lease_ids": [lease_id],
                "slots": self._heartbeat_slots(0, "transcribe"),
            },
        )

    def heartbeat_voice_profile(self, worker_id: str, lease_id: str) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            {
                "lease_ids": [],
                "voice_profile_lease_ids": [lease_id],
                "slots": self._heartbeat_slots(0, VOICE_PROFILE_CAPABILITY),
            },
        )

    def heartbeat_voice_generation(self, worker_id: str, lease_id: str) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            {
                "lease_ids": [],
                "voice_generation_lease_ids": [lease_id],
                "slots": self._heartbeat_slots(0, OFFLINE_TTS_CAPABILITY),
            },
        )

    def heartbeat_voice_design_validation(
        self, worker_id: str, lease_id: str, capability: str
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            {
                "lease_ids": [],
                "voice_design_validation_lease_ids": [lease_id],
                "slots": self._heartbeat_slots(0, capability),
            },
        )

    def heartbeat_voice_design_candidate(self, worker_id: str, lease_id: str) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            {
                "lease_ids": [],
                "voice_design_lease_ids": [lease_id],
                "slots": self._heartbeat_slots(0, VOICE_DESIGN_CAPABILITY),
            },
        )

    def heartbeat_recovered(
        self,
        worker_id: str,
        lease_groups: RecoveredLeaseGroups,
    ) -> None:
        payload = {
            "lease_ids": lease_groups.get(RecoveredLeaseNamespace.MEDIA, []),
            "voice_profile_lease_ids": lease_groups.get(
                RecoveredLeaseNamespace.VOICE_PROFILE, []
            ),
            "voice_generation_lease_ids": lease_groups.get(
                RecoveredLeaseNamespace.VOICE_GENERATION, []
            ),
            "voice_design_validation_lease_ids": lease_groups.get(
                RecoveredLeaseNamespace.VOICE_DESIGN_VALIDATION, []
            ),
            "voice_design_lease_ids": lease_groups.get(
                RecoveredLeaseNamespace.VOICE_DESIGN_CANDIDATE, []
            ),
        }
        atomic_ids = lease_groups.get(RecoveredLeaseNamespace.ATOMIC, [])
        if atomic_ids:
            payload["atomic_lease_ids"] = atomic_ids
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/heartbeat",
            payload,
        )

    def complete_voice_generation(
        self, worker_id: str, lease_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-generations/"
            f"{quote(lease_id, safe='')}/complete",
            result,
        )
        generation = payload.get("generation")
        if not isinstance(generation, dict):
            raise RuntimeError("Hub voice generation completion response is invalid")
        return generation

    def fail_voice_generation(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        retryable: bool,
    ) -> dict[str, Any]:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-generations/"
            f"{quote(lease_id, safe='')}/fail",
            _worker_failure_payload(
                error_code="voice_generation_failed",
                message=message,
                retryable=retryable,
            ),
        )
        generation = payload.get("generation")
        return generation if isinstance(generation, dict) else {}

    def complete_voice_profile(
        self, worker_id: str, lease_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-profiles/"
            f"{quote(lease_id, safe='')}/complete",
            result,
        )
        profile = payload.get("profile")
        if not isinstance(profile, dict):
            raise RuntimeError("Hub Voice Profile completion response is invalid")
        return profile

    def fail_voice_profile(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        retryable: bool,
    ) -> dict[str, Any]:
        failure = _worker_failure_payload(
            error_code="voice_extraction_failed",
            message=message,
            retryable=retryable,
        )
        payload = self._post(
            f"/api/workers/{quote(worker_id, safe='')}/voice-profiles/"
            f"{quote(lease_id, safe='')}/fail",
            failure,
        )
        profile = payload.get("profile")
        if not isinstance(profile, dict):
            profile = {}
        relay = payload.get("relay")
        if isinstance(relay, dict):
            session_id = str(relay.get("session_id") or "")
            hub_deadline = str(relay.get("recovery_expires_at") or "")
            if session_id and hub_deadline:
                with self._relay_lock:
                    record = self._relay_records().get(session_id)
                    if record is not None:
                        self._reconcile_relay_recovery_deadline_locked(
                            session_id,
                            self._managed_relay_file(record),
                            hub_deadline,
                        )
            profile = {**profile, "relay": relay}
        return profile

    def fetch_voice_relay(
        self,
        worker_id: str,
        lease_id: str,
        source: dict[str, Any],
    ) -> Path:
        return self.download_relay(
            worker_id,
            lease_id,
            str(source.get("relay_token") or ""),
            str(source.get("filename") or "voice-reference"),
            int(source.get("size") or 0),
            str(source.get("sha256") or ""),
            session_id=str(source.get("session_id") or "") or None,
            hub_recovery_expires_at=(
                str(source.get("relay_recovery_expires_at") or "") or None
            ),
        )

    def fetch_voice_profile_source(
        self, worker_id: str, lease: dict[str, Any]
    ) -> bytes:
        path = (
            f"/api/workers/{quote(worker_id, safe='')}/voice-profiles/"
            f"{quote(str(lease['profile_id']), safe='')}/source/"
            f"{quote(str(lease['lease_id']), safe='')}"
        )
        headers = (
            {"Authorization": f"Bearer {self.credential}"} if self.credential else {}
        )
        with urlopen(
            Request(f"{self.hub_url}{path}", headers=headers, method="GET"), timeout=30
        ) as response:
            data = response.read(MAX_VOICE_SOURCE_BYTES + 1)
        if len(data) > MAX_VOICE_SOURCE_BYTES:
            raise RuntimeError("Hub-managed Voice Profile source exceeds size limit")
        return data

    def complete(
        self,
        worker_id: str,
        lease_id: str,
        main_transcript: str,
        srt: str,
        **metadata: Any,
    ) -> None:
        payload = {"main_transcript": main_transcript, "srt": srt}
        metadata.pop("verified_platform_caption", None)
        payload.update(metadata)
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/leases/"
            f"{quote(lease_id, safe='')}/complete",
            payload,
        )

    def complete_analysis_route(
        self,
        worker_id: str,
        lease_id: str,
        route_output: str,
        execution_ms: int,
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/leases/"
            f"{quote(lease_id, safe='')}/complete",
            {"route_output": route_output, "execution_ms": execution_ms},
        )

    def complete_analysis_generation(
        self,
        worker_id: str,
        lease_id: str,
        analysis_result: dict[str, Any],
        execution_ms: int,
    ) -> None:
        self._post(
            f"/api/workers/{quote(worker_id, safe='')}/leases/"
            f"{quote(lease_id, safe='')}/complete",
            {"analysis_result": analysis_result, "execution_ms": execution_ms},
        )

    def fail(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        error_code: str = "asr_failed",
        retryable: bool = True,
    ) -> dict[str, Any]:
        return self._post(
            f"/api/workers/{quote(worker_id, safe='')}/leases/"
            f"{quote(lease_id, safe='')}/fail",
            _worker_failure_payload(
                error_code=error_code,
                message=message,
                retryable=retryable,
            ),
            ensure_ascii=True,
        )

    def fail_analysis(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        execution_ms: int,
    ) -> dict[str, Any]:
        return self._post(
            f"/api/workers/{quote(worker_id, safe='')}/leases/"
            f"{quote(lease_id, safe='')}/fail",
            _worker_failure_payload(
                error_code="analysis_failed",
                message=message,
                retryable=True,
                execution_ms=execution_ms,
            ),
            ensure_ascii=True,
        )

    def download_relay(
        self,
        worker_id: str,
        lease_id: str,
        token: str,
        filename: str,
        expected_size: int,
        expected_sha256: str,
        *,
        session_id: str | None = None,
        hub_recovery_expires_at: str | None = None,
    ) -> Path:
        if expected_size < 1 or expected_size > MAX_RELAY_UPLOAD_BYTES:
            raise RuntimeError("Hub relay size is invalid")
        with self._relay_lock:
            prepared = self._prepare_relay_download_locked(
                lease_id,
                filename,
                expected_size,
                expected_sha256,
                session_id=session_id,
                hub_recovery_expires_at=hub_recovery_expires_at,
            )
        relay_session_id, directory, path, reused = prepared
        if reused:
            return path

        headers = {
            "X-SoVoice-Lease": lease_id,
            "X-SoVoice-Relay-Grant": token,
        }
        if self.credential:
            headers["Authorization"] = f"Bearer {self.credential}"
        request = Request(
            f"{self.hub_url}/api/relay/download",
            headers=headers,
            method="GET",
        )
        digest = sha256()
        size = 0
        try:
            with urlopen(request, timeout=30) as response, path.open("wb") as output:
                declared_size = int(response.headers.get("Content-Length") or -1)
                declared_sha256 = str(response.headers.get("X-SoVoice-SHA256") or "")
                if declared_size != expected_size or declared_sha256 != expected_sha256:
                    raise RuntimeError("Hub relay metadata does not match lease")
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > expected_size:
                        raise RuntimeError("Hub relay exceeded declared size")
                    output.write(chunk)
                    digest.update(chunk)
            if size != expected_size or digest.hexdigest() != expected_sha256:
                raise RuntimeError("Hub relay content failed size or checksum validation")
            with self._relay_lock:
                record = self._active_download_record_locked(
                    relay_session_id, directory, lease_id
                )
                record["phase"] = "downloaded"
                record["updated_at"] = self.clock().isoformat()
                records = self._relay_records()
                records[relay_session_id] = record
                self._write_relay_records(records)
            return path
        except Exception:
            with self._relay_lock:
                records = self._relay_records()
                record = records.get(relay_session_id)
                if (
                    record is not None
                    and relay_session_id in self._active_relay_sessions
                    and str(record.get("status") or "") == "in_use"
                    and str(record.get("phase") or "") == "downloading"
                    and str(record.get("path") or "") == directory.name
                    and str(record.get("lease_id") or "") == lease_id
                ):
                    self._cleanup_relay_temp_locked(
                        directory,
                        session_id=relay_session_id,
                        terminal_status="cleaned",
                    )
            raise

    def _prepare_relay_download_locked(
        self,
        lease_id: str,
        filename: str,
        expected_size: int,
        expected_sha256: str,
        *,
        session_id: str | None,
        hub_recovery_expires_at: str | None,
    ) -> tuple[str, Path, Path, bool]:
        self._cleanup_orphaned_relay_temps_locked(recover_in_use=False)
        if session_id:
            if session_id in self._active_relay_sessions:
                raise RuntimeError("relay session is already active")
            records = self._relay_records()
            record = records.get(session_id)
            if record is not None and str(record.get("status") or "") in {
                "downloading", "downloaded", "recovery_pending", "in_use"
            }:
                candidate = self._managed_relay_file(record)
                if self._relay_file_matches(candidate, expected_size, expected_sha256):
                    record["lease_id"] = lease_id
                    record["status"] = "in_use"
                    record["phase"] = "downloaded"
                    record["recovery_expires_at"] = self._recovery_deadline(
                        str(record.get("recovery_expires_at") or ""),
                        hub_recovery_expires_at,
                    ).isoformat()
                    record["updated_at"] = self.clock().isoformat()
                    self._active_relay_sessions.add(session_id)
                    self._write_relay_records(records)
                    return session_id, candidate.parent, candidate, True
                if not self.cleanup_relay_temp(candidate.parent, session_id=session_id):
                    raise RuntimeError("invalid retained relay could not be cleaned")
        directory = Path(
            tempfile.mkdtemp(prefix="sovoice-relay-", dir=self.relay_temp_root)
        )
        path = directory / (Path(filename).name or "relay-media")
        relay_session_id = session_id or directory.name.removeprefix("sovoice-relay-")
        records = self._relay_records()
        records[relay_session_id] = {
            "session_id": relay_session_id,
            "lease_id": lease_id,
            "path": directory.name,
            "filename": path.name,
            "expected_size": expected_size,
            "expected_sha256": expected_sha256,
            "status": "in_use",
            "phase": "downloading",
            "recovery_expires_at": self._recovery_deadline(
                "", hub_recovery_expires_at
            ).isoformat(),
            "updated_at": self.clock().isoformat(),
        }
        self._active_relay_sessions.add(relay_session_id)
        self._write_relay_records(records)
        return relay_session_id, directory, path, False

    def _active_download_record_locked(
        self, session_id: str, directory: Path, lease_id: str
    ) -> dict[str, Any]:
        records = self._relay_records()
        record = records.get(session_id)
        if (
            session_id not in self._active_relay_sessions
            or record is None
            or str(record.get("status") or "") != "in_use"
            or str(record.get("path") or "") != directory.name
            or str(record.get("lease_id") or "") != lease_id
        ):
            raise RuntimeError("relay download ownership changed")
        return record

    @staticmethod
    def _relay_file_matches(path: Path, expected_size: int, expected_sha256: str) -> bool:
        if not path.is_file() or path.stat().st_size != expected_size:
            return False
        return _sha256_path(path) == expected_sha256


class LocalWorkerClient:
    def __init__(
        self,
        store: MediaStore,
        realtime_store: RealtimeStore | None = None,
        voice_store: VoiceProfileStore | None = None,
        relay_store: FileRelayStore | None = None,
        voice_studio: VoiceStudioStore | None = None,
        voice_design: VoiceDesignStore | None = None,
        realtime_tts_store: RealtimeTTSStore | None = None,
        atomic_store: AtomicOperationStore | None = None,
    ) -> None:
        self.store = store
        self.realtime_store = realtime_store
        self.voice_store = voice_store
        self.relay_store = relay_store
        self.voice_studio = voice_studio
        self.voice_design = voice_design
        self.realtime_tts_store = realtime_tts_store
        self.atomic_store = atomic_store
        self._voice_profile_capable = False
        self._voice_generation_capable = False
        self._slot_keys = ("transcribe", "realtime_asr")

    def _reconcile_relay_expiry(self) -> None:
        if self.relay_store is None:
            return
        self.relay_store.expire()
        for session_id in self.relay_store.pending_expired_media_syncs():
            self.store.expire_relay_session(session_id)
            self.relay_store.mark_media_expiry_synced(session_id)
        if self.voice_store is not None:
            for session_id in self.relay_store.pending_expired_voice_syncs():
                self.voice_store.expire_relay_session(session_id)
                self.relay_store.mark_voice_expiry_synced(session_id)

    def register(self, descriptor: dict[str, Any]) -> dict[str, Any]:
        worker_id = str(descriptor["worker_id"])
        self._voice_profile_capable = VOICE_PROFILE_CAPABILITY in descriptor.get(
            "capabilities", []
        )
        self._voice_generation_capable = OFFLINE_TTS_CAPABILITY in descriptor.get(
            "capabilities", []
        )
        slots = descriptor.get("slots")
        if isinstance(slots, dict):
            self._slot_keys = tuple(str(key) for key in slots)
        worker = self.store.register_worker(
            worker_id,
            descriptor["capabilities"],
            software_version=str(descriptor["software_version"]),
            protocol_version=int(
                descriptor.get("protocol_version", WORKER_PROTOCOL_VERSION)
            ),
            model_revisions=descriptor["model_revisions"],
            slots=descriptor["slots"],
            mode=str(descriptor["mode"]),
        )
        self._reconcile_relay_expiry()
        voice_profile_leases = (
            self.voice_store.active_worker_leases(worker_id, worker)
            if self._voice_profile_capable and self.voice_store is not None
            else []
        )
        prepared_voice_leases = []
        for lease in voice_profile_leases:
            outcome = prepare_voice_relay_lease(
                self.relay_store,
                self.voice_store,
                worker_id,
                lease,
                reconcile_relays=self._reconcile_relay_expiry,
            )
            if outcome == VOICE_RELAY_READY:
                prepared_voice_leases.append(lease)
        voice_profile_leases = prepared_voice_leases
        voice_generation_leases = (
            self.voice_studio.active_worker_leases(worker_id)
            if self._voice_generation_capable and self.voice_studio is not None
            else []
        )
        voice_design_validation_leases = (
            self.voice_design.active_validation_leases(worker_id)
            if self.voice_design is not None
            and any(
                str(capability).startswith("analysis.")
                for capability in descriptor.get("capabilities", [])
            )
            else []
        )
        voice_design_leases = (
            self.voice_design.active_candidate_leases(worker_id)
            if self.voice_design is not None
            and VOICE_DESIGN_CAPABILITY in descriptor.get("capabilities", [])
            else []
        )
        return {
            "worker": worker,
            "leases": self.store.active_worker_leases(worker_id),
            "voice_profile_leases": voice_profile_leases,
            "voice_generation_leases": voice_generation_leases,
            "voice_design_validation_leases": voice_design_validation_leases,
            "voice_design_leases": voice_design_leases,
            "atomic_leases": self.atomic_store.active(worker_id)
            if self.atomic_store
            else [],
        }

    def claim_atomic(self, worker_id: str) -> dict[str, Any] | None:
        if self.atomic_store is None:
            return None
        worker = next(
            (
                item
                for item in self.store.list_workers()
                if item["worker_id"] == worker_id
            ),
            None,
        )
        if worker is None:
            raise FileNotFoundError(f"worker not found: {worker_id}")
        return self.atomic_store.claim(worker_id, worker)

    def fetch_atomic_audio(
        self, worker_id: str, operation: dict[str, Any], destination: Path
    ) -> None:
        if self.atomic_store is None:
            raise RuntimeError("atomic operation store is not configured")
        self.atomic_store.copy_input_to(
            worker_id, str(operation["lease_id"]), destination
        )

    def complete_atomic(
        self, worker_id: str, operation: dict[str, Any], result: dict[str, Any]
    ) -> None:
        if self.atomic_store is None:
            raise RuntimeError("atomic operation store is not configured")
        self.atomic_store.complete(worker_id, str(operation["lease_id"]), result)

    def fail_atomic(
        self, worker_id: str, operation: dict[str, Any], message: str
    ) -> None:
        if self.atomic_store is None:
            raise RuntimeError("atomic operation store is not configured")
        self.atomic_store.fail(worker_id, str(operation["lease_id"]), message)

    def claim(self, worker_id: str) -> dict[str, Any] | None:
        return self.store.claim_work(worker_id)

    def _registered_worker(self, worker_id: str) -> dict[str, Any]:
        worker = next(
            (
                item
                for item in self.store.list_workers()
                if str(item["worker_id"]) == worker_id
            ),
            None,
        )
        if worker is None:
            raise FileNotFoundError(f"worker not found: {worker_id}")
        return worker

    def claim_voice_profile(self, worker_id: str) -> dict[str, Any] | None:
        if self.voice_store is None:
            return None
        self._reconcile_relay_expiry()
        worker = self._registered_worker(worker_id)
        lease = self.voice_store.claim_profile(worker_id, worker)
        if lease is None:
            return None
        outcome = prepare_voice_relay_lease(
            self.relay_store,
            self.voice_store,
            worker_id,
            lease,
            reconcile_relays=self._reconcile_relay_expiry,
        )
        return lease if outcome == VOICE_RELAY_READY else None

    def claim_voice_generation(self, worker_id: str) -> dict[str, Any] | None:
        if self.voice_studio is None:
            return None
        worker = self._registered_worker(worker_id)
        return self.voice_studio.claim_generation(worker_id, worker)

    def fetch_voice_generation_reference(
        self, worker_id: str, lease: dict[str, Any], destination: Path
    ) -> None:
        if self.voice_studio is None:
            raise RuntimeError("voice studio store is not configured")
        destination.write_bytes(
            self.voice_studio.reference_audio(
                worker_id,
                str(lease["generation_id"]),
                str(lease["lease_id"]),
            )
        )

    def fetch_voice_generation_feature(
        self, worker_id: str, lease: dict[str, Any], destination: Path
    ) -> None:
        if self.voice_studio is None:
            raise RuntimeError("voice studio store is not configured")
        destination.write_bytes(
            self.voice_studio.speaker_feature(
                worker_id,
                str(lease["generation_id"]),
                str(lease["lease_id"]),
            )
        )

    def claim_voice_design_validation(self, worker_id: str) -> dict[str, Any] | None:
        if self.voice_design is None:
            return None
        worker = self._registered_worker(worker_id)
        return self.voice_design.claim_validation(worker_id, worker)

    def claim_voice_design_candidate(self, worker_id: str) -> dict[str, Any] | None:
        if self.voice_design is None:
            return None
        worker = self._registered_worker(worker_id)
        return self.voice_design.claim_candidate(worker_id, worker)

    def complete_voice_design_validation(
        self, worker_id: str, lease_id: str, result: dict[str, str]
    ) -> None:
        if self.voice_design is None:
            raise RuntimeError("voice design store is not configured")
        self.voice_design.complete_validation(worker_id, lease_id, result)

    def fail_voice_design_validation(
        self, worker_id: str, lease_id: str, reason: str
    ) -> None:
        if self.voice_design is None:
            raise RuntimeError("voice design store is not configured")
        self.voice_design.fail_validation(worker_id, lease_id, reason)

    def complete_voice_design_candidate(
        self, worker_id: str, lease_id: str, result: dict[str, Any]
    ) -> None:
        if self.voice_design is None:
            raise RuntimeError("voice design store is not configured")
        self.voice_design.complete_candidate(worker_id, lease_id, result)

    def fail_voice_design_candidate(
        self, worker_id: str, lease_id: str, reason: str
    ) -> None:
        if self.voice_design is None:
            raise RuntimeError("voice design store is not configured")
        self.voice_design.fail_candidate(worker_id, lease_id, reason)

    def register_voice_local_file(
        self, worker_id: str, owner_id: str, path: Path
    ) -> dict[str, Any]:
        if self.voice_store is None:
            raise RuntimeError("voice profile store is not configured")
        path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Worker-local voice file not found: {path}")
        return self.voice_store.create_local_file_handoff(
            worker_id=worker_id,
            owner_id=owner_id,
            path=str(path),
            filename=path.name,
            sha256_digest=_sha256_path(path),
            size=path.stat().st_size,
        )

    def cancel_voice_local_file(self, worker_id: str, handoff_id: str) -> dict[str, Any]:
        if self.voice_store is None:
            raise RuntimeError("voice profile store is not configured")
        return self.voice_store.cancel_local_file_handoff(worker_id, handoff_id)

    def claim_realtime(self, worker_id: str) -> dict[str, Any] | None:
        if self.realtime_store is None:
            return None
        return self.realtime_store.claim_operation(worker_id)

    def claim_realtime_tts(self, worker_id: str) -> dict[str, Any] | None:
        if self.realtime_tts_store is None:
            return None
        return self.realtime_tts_store.claim(worker_id)

    def claim_realtime_top_tier(self, worker_id: str) -> dict[str, Any] | None:
        with connect_sqlite(self.store.database_path) as connection:
            order = realtime_claim_order(connection, worker_id)
        for kind in order:
            operation = (
                self.claim_realtime(worker_id)
                if kind == REALTIME_ASR
                else self.claim_realtime_tts(worker_id)
            )
            if operation is not None:
                return {"kind": kind, "operation": operation}
        return None

    def push_realtime_tts_chunk(
        self, worker_id: str, operation: dict[str, Any], data: bytes
    ) -> None:
        if self.realtime_tts_store is None:
            raise RuntimeError("realtime TTS store is not configured")
        self.realtime_tts_store.push_chunk(
            worker_id,
            str(operation["generation_id"]),
            str(operation["lease_id"]),
            data,
        )

    def fetch_realtime_tts_reference(
        self, worker_id: str, operation: dict[str, Any], destination: Path
    ) -> None:
        if self.realtime_tts_store is None:
            raise RuntimeError("realtime TTS store is not configured")
        destination.write_bytes(
            self.realtime_tts_store.reference_audio(
                worker_id,
                str(operation["generation_id"]),
                str(operation["lease_id"]),
            )
        )

    def complete_realtime_tts(
        self, worker_id: str, operation: dict[str, Any]
    ) -> None:
        if self.realtime_tts_store is None:
            raise RuntimeError("realtime TTS store is not configured")
        self.realtime_tts_store.complete(
            worker_id,
            str(operation["generation_id"]),
            str(operation["lease_id"]),
        )

    def fail_realtime_tts(
        self, worker_id: str, operation: dict[str, Any], message: str
    ) -> None:
        if self.realtime_tts_store is None:
            raise RuntimeError("realtime TTS store is not configured")
        self.realtime_tts_store.fail(
            worker_id,
            str(operation["generation_id"]),
            str(operation["lease_id"]),
            message,
        )

    def fetch_realtime_audio(
        self, worker_id: str, operation: dict[str, Any], destination: Path
    ) -> None:
        if self.realtime_store is None:
            raise RuntimeError("realtime store is not configured")
        source = self.realtime_store.operation_audio(
            worker_id,
            str(operation["operation_id"]),
            str(operation["lease_id"]),
        )
        shutil.copyfile(source, destination)

    def complete_realtime(
        self, worker_id: str, operation: dict[str, Any], result: dict[str, Any]
    ) -> None:
        if self.realtime_store is None:
            raise RuntimeError("realtime store is not configured")
        self.realtime_store.complete_operation(
            worker_id,
            str(operation["operation_id"]),
            str(operation["lease_id"]),
            result,
        )

    def fail_realtime(
        self, worker_id: str, operation: dict[str, Any], message: str
    ) -> None:
        if self.realtime_store is None:
            raise RuntimeError("realtime store is not configured")
        self.realtime_store.fail_operation(
            worker_id,
            str(operation["operation_id"]),
            str(operation["lease_id"]),
            message,
        )

    def heartbeat(
        self,
        worker_id: str,
        lease_ids: list[str],
        available: int,
        capability: str | None = None,
    ) -> None:
        slots = (
            {capability: available}
            if capability is not None
            else {key: available for key in self._slot_keys}
        )
        try:
            self.store.heartbeat_worker(
                worker_id,
                lease_ids,
                slots=slots,
            )
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                f"local worker heartbeat was blocked by SQLite contention: {exc}"
            ) from exc

    def heartbeat_realtime(self, worker_id: str, lease_id: str) -> None:
        if self.realtime_store is None:
            raise RuntimeError("realtime store is not configured")
        self.store.heartbeat_worker(
            worker_id,
            [],
            slots={REALTIME_ASR: 0},
        )
        self.realtime_store.renew_operation(worker_id, lease_id)

    def heartbeat_atomic(self, worker_id: str, lease_id: str) -> None:
        if self.atomic_store is None:
            raise RuntimeError("atomic operation store is not configured")
        self.store.heartbeat_worker(
            worker_id,
            [],
            slots={"transcribe": 0},
        )
        self.atomic_store.heartbeat(worker_id, [lease_id])

    def heartbeat_voice_profile(self, worker_id: str, lease_id: str) -> None:
        if self.voice_store is None:
            raise RuntimeError("voice profile store is not configured")
        self.store.heartbeat_worker(
            worker_id,
            [],
            slots={VOICE_PROFILE_CAPABILITY: 0},
        )
        self.voice_store.heartbeat(worker_id, [lease_id])

    def heartbeat_voice_generation(self, worker_id: str, lease_id: str) -> None:
        if self.voice_studio is None:
            raise RuntimeError("voice studio store is not configured")
        self.store.heartbeat_worker(
            worker_id,
            [],
            slots={OFFLINE_TTS_CAPABILITY: 0},
        )
        self.voice_studio.heartbeat(worker_id, [lease_id])

    def heartbeat_voice_design_validation(
        self, worker_id: str, lease_id: str, capability: str
    ) -> None:
        if self.voice_design is None:
            raise RuntimeError("voice design store is not configured")
        try:
            self.store.heartbeat_worker(
                worker_id,
                [],
                slots={capability: 0},
            )
            self.voice_design.heartbeat_validation(worker_id, [lease_id])
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                "voice design validation heartbeat was blocked by SQLite "
                f"contention: {exc}"
            ) from exc

    def heartbeat_voice_design_candidate(self, worker_id: str, lease_id: str) -> None:
        if self.voice_design is None:
            raise RuntimeError("voice design store is not configured")
        try:
            self.store.heartbeat_worker(
                worker_id,
                [],
                slots={VOICE_DESIGN_CAPABILITY: 0},
            )
            self.voice_design.heartbeat_candidates(worker_id, [lease_id])
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                "voice design candidate heartbeat was blocked by SQLite "
                f"contention: {exc}"
            ) from exc

    def heartbeat_recovered(
        self,
        worker_id: str,
        lease_groups: RecoveredLeaseGroups,
    ) -> None:
        atomic_ids = lease_groups.get(RecoveredLeaseNamespace.ATOMIC, [])
        media_ids = lease_groups.get(RecoveredLeaseNamespace.MEDIA, [])
        voice_profile_ids = lease_groups.get(
            RecoveredLeaseNamespace.VOICE_PROFILE, []
        )
        voice_generation_ids = lease_groups.get(
            RecoveredLeaseNamespace.VOICE_GENERATION, []
        )
        voice_design_validation_ids = lease_groups.get(
            RecoveredLeaseNamespace.VOICE_DESIGN_VALIDATION, []
        )
        voice_design_candidate_ids = lease_groups.get(
            RecoveredLeaseNamespace.VOICE_DESIGN_CANDIDATE, []
        )
        try:
            self.store.heartbeat_worker(
                worker_id,
                media_ids,
            )
            if atomic_ids:
                if self.atomic_store is None:
                    raise RuntimeError("atomic operation store is not configured")
                self.atomic_store.heartbeat(worker_id, atomic_ids)
            if voice_profile_ids:
                if self.voice_store is None:
                    raise RuntimeError("voice profile store is not configured")
                self.voice_store.heartbeat(worker_id, voice_profile_ids)
            if voice_generation_ids:
                if self.voice_studio is None:
                    raise RuntimeError("voice studio store is not configured")
                self.voice_studio.heartbeat(worker_id, voice_generation_ids)
            if voice_design_validation_ids:
                if self.voice_design is None:
                    raise RuntimeError("voice design store is not configured")
                self.voice_design.heartbeat_validation(
                    worker_id, voice_design_validation_ids
                )
            if voice_design_candidate_ids:
                if self.voice_design is None:
                    raise RuntimeError("voice design store is not configured")
                self.voice_design.heartbeat_candidates(
                    worker_id, voice_design_candidate_ids
                )
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                f"recovered lease heartbeat was blocked by SQLite contention: {exc}"
            ) from exc

    def complete_voice_generation(
        self, worker_id: str, lease_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        if self.voice_studio is None:
            raise RuntimeError("voice studio store is not configured")
        return self.voice_studio.complete_generation(worker_id, lease_id, result)

    def fail_voice_generation(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        retryable: bool,
    ) -> dict[str, Any]:
        if self.voice_studio is None:
            raise RuntimeError("voice studio store is not configured")
        return self.voice_studio.fail_generation(
            worker_id, lease_id, message, retryable=retryable
        )

    def fetch_voice_relay(
        self,
        worker_id: str,
        lease_id: str,
        source: dict[str, Any],
    ) -> Path:
        if self.voice_store is None or self.relay_store is None:
            raise RuntimeError("local Worker voice relay is not configured")
        authorized = self.relay_store.authorize_relay(
            str(source.get("relay_token") or ""), worker_id, lease_id
        )
        self.voice_store.validate_relay_lease(
            worker_id, lease_id, str(authorized["session_id"])
        )
        path = self.relay_store.relay_path(str(authorized["session_id"]))
        if (
            path.stat().st_size != int(source.get("size") or 0)
            or _sha256_path(path) != str(source.get("sha256") or "")
        ):
            raise RuntimeError("local Worker voice relay failed integrity validation")
        return path

    def fetch_media_relay(
        self, worker_id: str, lease_id: str, session_id: str
    ) -> Path:
        if self.relay_store is None:
            raise RuntimeError("local Worker media relay is not configured")
        expected = self.store.validate_relay_lease(worker_id, lease_id, session_id)
        self.relay_store.issue_download_grant(
            session_id,
            worker_id,
            lease_id,
            lease_expires_at=str(expected["expires_at"]),
        )
        path = self.relay_store.relay_path(session_id)
        if not path.is_file() or _sha256_path(path) != str(expected["sha256"]):
            raise RuntimeError("local Worker media relay failed integrity validation")
        return path

    def fetch_voice_profile_source(
        self, worker_id: str, lease: dict[str, Any]
    ) -> bytes:
        if self.voice_store is None:
            raise RuntimeError("voice profile store is not configured")
        return self.voice_store.pending_source(
            worker_id,
            str(lease["profile_id"]),
            str(lease["lease_id"]),
        )

    def complete_voice_profile(
        self, worker_id: str, lease_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        if self.voice_store is None:
            raise RuntimeError("voice profile store is not configured")
        profile = self.voice_store.complete_profile(worker_id, lease_id, result)
        source = profile.get("source")
        if (
            profile.get("status") == "ready"
            and self.relay_store is not None
            and isinstance(source, dict)
            and VoiceSourceKind.from_source(source) is VoiceSourceKind.RELAY_UPLOAD
        ):
            try:
                self.relay_store.mark_succeeded(str(source["session_id"]), lease_id)
            except (OSError, RelayConflictError, RelayForbiddenError) as exc:
                print(
                    "local Voice Profile accepted; relay cleanup will be reconciled:",
                    exc,
                )
        return profile

    def fail_voice_profile(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        retryable: bool,
    ) -> dict[str, Any]:
        if self.voice_store is None:
            raise RuntimeError("voice profile store is not configured")
        failure = _worker_failure_payload(
            error_code="voice_extraction_failed",
            message=message,
            retryable=retryable,
        )
        try:
            profile = self.voice_store.fail_profile(
                worker_id,
                lease_id,
                error_code=str(failure["error_code"]),
                message=str(failure["message"]),
                retryable=bool(failure["retryable"]),
            )
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                f"local voice failure report was blocked by SQLite contention: {exc}"
            ) from exc
        source = profile.get("source")
        relay = None
        if (
            self.relay_store is not None
            and isinstance(source, dict)
            and VoiceSourceKind.from_source(source) is VoiceSourceKind.RELAY_UPLOAD
        ):
            try:
                relay = self.relay_store.mark_failed(
                    str(source["session_id"]), lease_id
                )
            except (OSError, RelayConflictError, RelayForbiddenError) as exc:
                print(
                    "local Voice Profile failure accepted; relay state will be reconciled:",
                    exc,
                )
        return {**profile, **({"relay": relay} if relay is not None else {})}

    def complete(
        self,
        worker_id: str,
        lease_id: str,
        main_transcript: str,
        srt: str,
        **metadata: Any,
    ) -> None:
        detail = self.store.complete_transcribe(
            worker_id,
            lease_id,
            main_transcript,
            srt,
            **metadata,
        )
        media = detail.get("media") if isinstance(detail, dict) else None
        relay_session_id = (
            str(media.get("relay_session_id") or "") if isinstance(media, dict) else ""
        )
        if relay_session_id and self.relay_store is not None:
            try:
                self.relay_store.mark_succeeded(relay_session_id, lease_id)
            except (OSError, RelayConflictError, RelayForbiddenError) as exc:
                print(
                    "local media transcribe accepted; relay cleanup will be "
                    f"reconciled: {exc}"
                )

    def complete_analysis_route(
        self,
        worker_id: str,
        lease_id: str,
        route_output: str,
        execution_ms: int,
    ) -> None:
        try:
            self.store.complete_analysis_route(
                worker_id,
                lease_id,
                route_output,
                execution_ms=execution_ms,
            )
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                f"local analysis route completion was blocked by SQLite contention: {exc}"
            ) from exc

    def complete_analysis_generation(
        self,
        worker_id: str,
        lease_id: str,
        analysis_result: dict[str, Any],
        execution_ms: int,
    ) -> None:
        try:
            self.store.complete_analysis_generation(
                worker_id,
                lease_id,
                analysis_result,
                execution_ms=execution_ms,
            )
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                "local analysis generation completion was blocked by SQLite "
                f"contention: {exc}"
            ) from exc

    def fail(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        *,
        error_code: str = "asr_failed",
        retryable: bool = True,
    ) -> dict[str, Any]:
        payload = _worker_failure_payload(
            error_code=error_code,
            message=message,
            retryable=retryable,
        )
        return self.store.fail_work(
            worker_id,
            lease_id,
            error_code=str(payload["error_code"]),
            message=str(payload["message"]),
            retryable=bool(payload["retryable"]),
        )

    def fail_analysis(
        self,
        worker_id: str,
        lease_id: str,
        message: str,
        execution_ms: int,
    ) -> dict[str, Any]:
        payload = _worker_failure_payload(
            error_code="analysis_failed",
            message=message,
            retryable=True,
            execution_ms=execution_ms,
        )
        try:
            return self.store.fail_work(
                worker_id,
                lease_id,
                error_code=str(payload["error_code"]),
                message=str(payload["message"]),
                retryable=bool(payload["retryable"]),
                execution_ms=int(payload["execution_ms"]),
            )
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_contention(exc):
                raise
            raise TransientWorkerRequestError(
                f"local analysis failure report was blocked by SQLite contention: {exc}"
            ) from exc


WorkerClient = HubWorkerClient | LocalWorkerClient


def _run_relay_janitor_safely(client: WorkerClient) -> None:
    if not isinstance(client, HubWorkerClient):
        return
    try:
        client.run_relay_janitor()
    except (RuntimeError, OSError) as exc:
        try:
            print(f"worker relay janitor failed: {exc}")
        except Exception:  # noqa: BLE001
            pass


def _heartbeat_lease(
    client: WorkerClient,
    worker_id: str,
    lease_id: str,
    stop: Event,
    capability: str = "transcribe",
) -> None:
    retry_delay = min(
        WORKER_POLL_INTERVAL_SECONDS,
        WORKER_MAX_RECONNECT_SECONDS,
    )
    while not stop.wait(WORKER_HEARTBEAT_INTERVAL_SECONDS):
        _run_relay_janitor_safely(client)
        while True:
            try:
                client.heartbeat(
                    worker_id,
                    [lease_id],
                    0,
                    capability,
                )
            except TransientWorkerRequestError:
                if stop.wait(retry_delay):
                    return
                retry_delay = min(
                    retry_delay * 2,
                    WORKER_MAX_RECONNECT_SECONDS,
                )
                continue
            except (RuntimeError, sqlite3.OperationalError):
                return
            retry_delay = min(
                WORKER_POLL_INTERVAL_SECONDS,
                WORKER_MAX_RECONNECT_SECONDS,
            )
            break


def _retry_analysis_request(
    submit: Callable[[], object],
    heartbeat_stop: Event,
) -> None:
    retry_delay = 1.0
    while True:
        try:
            submit()
            return
        except TransientWorkerRequestError:
            heartbeat_stop.wait(retry_delay)
            retry_delay = min(retry_delay * 2, 20.0)


def _process_worker_lease(
    client: WorkerClient,
    pipeline: Pipeline,
    worker_id: str,
    lease: dict[str, Any],
) -> None:
    lease_id = str(lease["lease_id"])
    if str(lease.get("kind") or "") in {"analysis_route", "analysis_generate"}:
        if isinstance(client, HubWorkerClient):
            raise RuntimeError("analysis leases execute on the Hub")
        _process_analysis_lease(
            client,
            worker_id,
            lease,
            config=getattr(pipeline, "config", AppConfig()),
            base_dir=getattr(pipeline, "base_dir", Path.cwd()),
        )
        return
    client.heartbeat(worker_id, [lease_id], 0, "transcribe")
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=_heartbeat_lease,
        args=(client, worker_id, lease_id, heartbeat_stop, "transcribe"),
        daemon=True,
    )
    heartbeat.start()
    relay_path: Path | None = None
    relay_session_id = ""
    input_payload = lease.get("input")
    try:
        if isinstance(client, HubWorkerClient) and isinstance(input_payload, dict):
            relay_token = str(input_payload.get("relay_token") or "")
            if relay_token:
                relay_session_id = str(input_payload.get("relay_session_id") or "")
                if not relay_session_id:
                    raise ValueError("worker relay session ID is missing")
                relay_path = client.download_relay(
                    worker_id,
                    lease_id,
                    relay_token,
                    str(input_payload.get("relay_filename") or "relay-media"),
                    int(input_payload.get("relay_size") or 0),
                    str(input_payload.get("relay_sha256") or ""),
                    session_id=relay_session_id,
                    hub_recovery_expires_at=str(
                        input_payload.get("relay_recovery_expires_at") or ""
                    )
                    or None,
                )
                input_payload["url"] = relay_path.as_uri()
        elif isinstance(client, LocalWorkerClient) and isinstance(input_payload, dict):
            local_relay_session_id = str(input_payload.get("relay_session_id") or "")
            if local_relay_session_id:
                local_relay_path = client.fetch_media_relay(
                    worker_id, lease_id, local_relay_session_id
                )
                input_payload["url"] = local_relay_path.as_uri()
        if isinstance(input_payload, dict) and input_payload.get("local_file_sha256"):
            parsed = urlparse(str(input_payload.get("url") or ""))
            local_path = Path(unquote(parsed.path))
            if _sha256_path(local_path) != str(input_payload["local_file_sha256"]):
                raise RuntimeError("worker-local file changed since submission")
        result = process_pipeline_lease(pipeline, lease)
    except Exception as exc:  # noqa: BLE001
        print(
            f"worker transcribe failed (lease={lease_id}): {exc!r}",
            file=sys.stderr,
        )
        if relay_path is not None and isinstance(client, HubWorkerClient):
            client.retain_relay_temp(
                relay_session_id,
                lease_id,
                relay_path,
                reason="processing_failed",
                hub_recovery_expires_at=str(
                    input_payload.get("relay_recovery_expires_at") or ""
                )
                if isinstance(input_payload, dict)
                else None,
            )
        failure = client.fail(
            worker_id,
            lease_id,
            str(exc),
            error_code=(
                "source_unavailable"
                if isinstance(exc, PlatformSourceUnavailableError)
                else "no_speech_detected"
                if isinstance(exc, NoSpeechDetectedError)
                else "download_failed"
                if isinstance(exc, DownloadError)
                else "asr_failed"
            ),
            retryable=True,
        )
        if relay_path is not None and isinstance(client, HubWorkerClient):
            relay = failure.get("relay") if isinstance(failure, dict) else None
            hub_deadline = (
                str(relay.get("recovery_expires_at") or "")
                if isinstance(relay, dict)
                else ""
            )
            if hub_deadline:
                client.reconcile_relay_recovery_deadline(
                    relay_session_id,
                    relay_path,
                    hub_deadline,
                )
    else:
        try:
            if isinstance(result, PlatformCaption):
                client.complete(
                    worker_id,
                    lease_id,
                    result.main_transcript,
                    result.srt,
                    subtitle_source=result.subtitle_source,
                    subtitle_language=result.language,
                    source_subtitle=result.raw_subtitle,
                    source_subtitle_format=result.raw_format,
                    media_duration_seconds=result.media_duration_seconds,
                    verified_platform_caption=result,
                )
            else:
                metadata = {
                    "media_duration_seconds": result.media_duration_seconds,
                    "title": result.title,
                    "creator": result.creator,
                    "published_at": result.published_at,
                    "download_provider": result.download_provider,
                    "transcript_metrics": result.transcript_metrics,
                }
                client.complete(
                    worker_id,
                    lease_id,
                    result.main_transcript,
                    result.srt,
                    **{
                        key: value
                        for key, value in metadata.items()
                        if value is not None
                    },
                )
        except ValueError as exc:
            if not isinstance(client, LocalWorkerClient):
                raise
            client.fail(
                worker_id,
                lease_id,
                str(exc),
                error_code="asr_failed",
                retryable=True,
            )
            if not isinstance(result, PlatformCaption):
                pipeline.cleanup_transient(result.job_id)
            return
        except Exception:  # noqa: BLE001
            if relay_path is not None and isinstance(client, HubWorkerClient):
                client.retain_relay_temp(
                    relay_session_id,
                    lease_id,
                    relay_path,
                    reason="completion_submit_failed",
                    hub_recovery_expires_at=str(
                        input_payload.get("relay_recovery_expires_at") or ""
                    )
                    if isinstance(input_payload, dict)
                    else None,
                )
            raise
        if not isinstance(result, PlatformCaption):
            pipeline.cleanup_transient(result.job_id)
        if relay_path is not None and isinstance(client, HubWorkerClient):
            client.complete_relay_temp(relay_session_id, relay_path)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)


def _sha256_path(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def _read_voice_file(
    path: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    integrity_error: type[Exception],
    integrity_message: str,
) -> bytes:
    digest = sha256()
    chunks: list[bytes] = []
    total = 0
    try:
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise FileNotFoundError("Voice Profile source file is unavailable")
            opened_size = opened.st_size
            if opened_size < 1 or opened_size > MAX_VOICE_SOURCE_BYTES:
                raise ValueError(
                    "Voice Profile source is empty or exceeds the Worker limit"
                )
            if opened_size != expected_size:
                raise integrity_error(integrity_message)
            remaining = MAX_VOICE_SOURCE_BYTES + 1
            while remaining > 0:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_VOICE_SOURCE_BYTES:
                    raise ValueError(
                        "Voice Profile source is empty or exceeds the Worker limit"
                    )
                digest.update(chunk)
                chunks.append(chunk)
                remaining = MAX_VOICE_SOURCE_BYTES + 1 - total
    except (FileNotFoundError, IsADirectoryError) as exc:
        raise FileNotFoundError("Voice Profile source file is unavailable") from exc
    if total != opened_size or total != expected_size:
        raise integrity_error(integrity_message)
    if digest.hexdigest() != expected_sha256:
        raise integrity_error(integrity_message)
    return b"".join(chunks)


def _read_voice_url(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "SoVoice-Voice-Worker/1"})
    with voice_source_urlopen(request, timeout=30) as response:
        declared = int(response.headers.get("Content-Length") or -1)
        if declared > MAX_VOICE_SOURCE_BYTES:
            raise ValueError("Voice Profile source exceeds the Worker limit")
        chunks: list[bytes] = []
        total = 0
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_VOICE_SOURCE_BYTES:
                raise ValueError("Voice Profile source exceeds the Worker limit")
            chunks.append(chunk)
    if declared >= 0 and total != declared:
        raise RuntimeError("Voice Profile source ended before its declared size")
    data = b"".join(chunks)
    if not data:
        raise ValueError("Voice Profile source is empty")
    return data


def _voice_source_bytes(
    client: WorkerClient,
    worker_id: str,
    lease: dict[str, Any],
) -> tuple[bytes, Path | None, str]:
    input_payload = lease.get("input")
    if not isinstance(input_payload, dict):
        raise ValueError("Voice Profile lease input must be an object")
    source = input_payload.get("source")
    if not isinstance(source, dict):
        raise ValueError("Voice Profile lease source must be an object")
    source_kind = VoiceSourceKind.from_source(source)
    relay_path: Path | None = None
    relay_session_id = ""
    if source_kind is VoiceSourceKind.WORKER_LOCAL:
        if str(source.get("worker_id") or "") != worker_id:
            raise ValueError("Worker-local Voice Profile source belongs to another Worker")
        path = Path(str(source.get("path") or ""))
        expected_size = source.get("size")
        if (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or expected_size < 1
        ):
            raise ValueError("worker-local Voice Profile source size changed after handoff")
        data = _read_voice_file(
            path,
            expected_size=expected_size,
            expected_sha256=str(source.get("sha256") or ""),
            integrity_error=ValueError,
            integrity_message="worker-local Voice Profile source changed after handoff",
        )
        return data, None, ""
    if source_kind is VoiceSourceKind.RELAY_UPLOAD:
        relay_session_id = str(source.get("session_id") or "")
        relay_path = client.fetch_voice_relay(worker_id, str(lease["lease_id"]), source)
        data = _read_voice_file(
            relay_path,
            expected_size=int(source.get("size") or 0),
            expected_sha256=str(source.get("sha256") or ""),
            integrity_error=RuntimeError,
            integrity_message="relay Voice Profile source failed integrity validation",
        )
        return data, relay_path, relay_session_id
    if source_kind is VoiceSourceKind.AI_VOICE_DESIGN:
        data = client.fetch_voice_profile_source(worker_id, lease)
        expected = str(source.get("candidate_sha256") or "")
        if not data or sha256(data).hexdigest() != expected:
            raise RuntimeError("Hub-managed Voice Profile source failed integrity validation")
        return data, None, ""
    if source_kind.is_remote_download:
        url = str(source.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("remote Voice Profile source must use HTTP(S)")
        return _read_voice_url(url), None, ""
    raise ValueError("unsupported Voice Profile source type")


def _encoded_fake_artifact(data: bytes) -> dict[str, str]:
    return {
        "data_base64": base64.b64encode(data).decode("ascii"),
        "sha256": sha256(data).hexdigest(),
    }


def fake_voice_profile_result(
    lease: dict[str, Any], source_bytes: bytes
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
        raise ValueError("target speaker must be confirmed before Fake Worker extraction")
    if bool(source.get("mixed_audio")) and count < 2:
        raise ValueError("mixed audio cannot be converted directly into a Voice Profile")
    if not source_bytes:
        raise ValueError("Voice Profile source is empty")
    seed = sha256(source_bytes + b"\0" + target_id.encode("utf-8")).digest()
    reference = b"RIFFFAKE-REFERENCE\0" + seed + source_bytes[:256]
    segment = b"RIFFFAKE-DENOISED-SEGMENT\0" + seed + source_bytes[:128]
    feature = sha256(b"fake-feature\0" + seed).digest()
    cache = sha256(b"fake-cache\0" + seed).digest()
    return {
        "target_speaker_id": target_id,
        "isolated": True,
        "denoised": True,
        "reference_text": "Fake reference transcript.",
        "source_sha256": sha256(source_bytes).hexdigest(),
        "reference_audio": {
            "filename": "reference.wav",
            **_encoded_fake_artifact(reference),
        },
        "segments": [
            {
                "segment_id": "fake-recommended-1",
                "speaker_id": target_id,
                "start_ms": 0,
                "end_ms": 4000,
                "quality_score": 1.0,
                "recommended": True,
                **_encoded_fake_artifact(segment),
            }
        ],
        "feature": _encoded_fake_artifact(feature),
        "cache": [
            {"name": "fake-profile.cache", **_encoded_fake_artifact(cache)}
        ],
        "backend": "fake-voice-profile-worker",
        "backend_revision": "fake-voice-profile-v1",
    }


def fake_voice_speaker_candidate_result(
    lease: dict[str, Any], source_bytes: bytes
) -> dict[str, Any]:
    input_payload = lease.get("input")
    source = input_payload.get("source") if isinstance(input_payload, dict) else None
    if (
        not isinstance(source, dict)
        or input_payload.get("speaker_selection_required") is not True
    ):
        raise ValueError("Voice Profile lease is not waiting for speaker discovery")
    if not source_bytes:
        raise ValueError("Voice Profile source is empty")
    count = 2 if bool(source.get("mixed_audio")) else 1
    candidates = []
    for ordinal in range(1, count + 1):
        preview = (
            b"RIFFFAKE-SPEAKER-PREVIEW\0"
            + bytes([ordinal])
            + sha256(source_bytes).digest()
        )
        candidates.append(
            {
                "candidate_id": f"speaker-{ordinal}",
                "ordinal": ordinal,
                "segments": [
                    {
                        "start_ms": (ordinal - 1) * 4_000,
                        "end_ms": ordinal * 4_000,
                    }
                ],
                **_encoded_fake_artifact(preview),
            }
        )
    return {
        "speaker_candidates": candidates,
        "source_sha256": sha256(source_bytes).hexdigest(),
        "backend_revision": "fake-voice-profile-v1",
    }


def _heartbeat_voice_profile(
    client: WorkerClient,
    worker_id: str,
    lease_id: str,
    stop: Event,
) -> None:
    _heartbeat_voice_lease(
        client.heartbeat_voice_profile,
        worker_id,
        lease_id,
        stop,
    )


def _process_voice_profile_lease(
    client: WorkerClient,
    worker_id: str,
    lease: dict[str, Any],
    *,
    config: AppConfig | None = None,
) -> None:
    lease_id = str(lease["lease_id"])
    client.heartbeat_voice_profile(worker_id, lease_id)
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=_heartbeat_voice_profile,
        args=(client, worker_id, lease_id, heartbeat_stop),
        daemon=True,
    )
    heartbeat.start()
    relay_path: Path | None = None
    relay_session_id = ""
    lease_input = lease.get("input")
    lease_source = (
        lease_input.get("source") if isinstance(lease_input, dict) else None
    )
    hub_recovery_expires_at = (
        str(lease_source.get("relay_recovery_expires_at") or "") or None
        if isinstance(lease_source, dict)
        else None
    )
    try:
        try:
            source_bytes, relay_path, relay_session_id = _voice_source_bytes(
                client, worker_id, lease
            )
            backend_revision = str(lease.get("backend_revision") or "")
            selection_required = (
                isinstance(lease_input, dict)
                and lease_input.get("speaker_selection_required") is True
            )
            if backend_revision == COSYVOICE3_OFFLINE_REVISION:
                result = (
                    cosyvoice3_speaker_candidate_result(lease, source_bytes)
                    if selection_required
                    else cosyvoice3_voice_profile_result(
                        lease,
                        source_bytes,
                        reference_transcriber=(
                            (
                                lambda reference: _transcribe_voice_reference(
                                    config, reference
                                )
                            )
                            if config is not None
                            else None
                        ),
                    )
                )
            elif backend_revision == "fake-voice-profile-v1":
                result = (
                    fake_voice_speaker_candidate_result(lease, source_bytes)
                    if selection_required
                    else fake_voice_profile_result(lease, source_bytes)
                )
            else:
                raise ValueError(
                    "Voice Profile lease uses an unsupported backend revision"
                )
        except Exception as exc:  # noqa: BLE001
            if relay_path is not None and isinstance(client, HubWorkerClient):
                client.retain_relay_temp(
                    relay_session_id,
                    lease_id,
                    relay_path,
                    reason="voice_profile_processing_failed",
                    hub_recovery_expires_at=hub_recovery_expires_at,
                )
            client.fail_voice_profile(
                worker_id,
                lease_id,
                str(exc),
                retryable=not isinstance(exc, ValueError),
            )
            return
        try:
            client.complete_voice_profile(worker_id, lease_id, result)
        except Exception:  # noqa: BLE001
            if relay_path is not None and isinstance(client, HubWorkerClient):
                client.retain_relay_temp(
                    relay_session_id,
                    lease_id,
                    relay_path,
                    reason="voice_profile_completion_submit_failed",
                    hub_recovery_expires_at=hub_recovery_expires_at,
                )
            raise
        if relay_path is not None and isinstance(client, HubWorkerClient):
            client.complete_relay_temp(relay_session_id, relay_path)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)


def _transcribe_voice_reference(config: AppConfig, reference_wav: bytes) -> str:
    with tempfile.TemporaryDirectory(prefix="sovoice-voice-reference-asr-") as root:
        path = Path(root) / "reference.wav"
        path.write_bytes(reference_wav)
        backend = build_backend(config.asr)
        segments = backend.transcribe(
            path,
            language=config.asr.mlx_audio.language,
        )
    transcript = "\n".join(
        segment.text.strip() for segment in segments if segment.text.strip()
    ).strip()
    if not transcript:
        raise RuntimeError("Voice Profile reference ASR produced no transcript")
    return transcript


def _heartbeat_voice_generation(
    client: WorkerClient,
    worker_id: str,
    lease_id: str,
    stop: Event,
) -> None:
    _heartbeat_voice_lease(
        client.heartbeat_voice_generation,
        worker_id,
        lease_id,
        stop,
    )


def _process_voice_generation_lease(
    client: WorkerClient,
    worker_id: str,
    lease: dict[str, Any],
) -> None:
    lease_id = str(lease["lease_id"])
    client.heartbeat_voice_generation(worker_id, lease_id)
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=_heartbeat_voice_generation,
        args=(client, worker_id, lease_id, heartbeat_stop),
        daemon=True,
    )
    heartbeat.start()
    try:
        try:
            lease_input = lease.get("input")
            snapshot = (
                lease_input.get("snapshot")
                if isinstance(lease_input, dict)
                else None
            )
            if not isinstance(snapshot, dict):
                raise ValueError("voice generation lease snapshot is missing")
            if snapshot.get("backend") == COSYVOICE3_OFFLINE_BACKEND:
                with tempfile.TemporaryDirectory(
                    prefix="sovoice-offline-tts-"
                ) as root:
                    reference = Path(root) / "reference.wav"
                    feature = Path(root) / "speaker-feature.f32"
                    client.fetch_voice_generation_reference(
                        worker_id, lease, reference
                    )
                    client.fetch_voice_generation_feature(worker_id, lease, feature)
                    result = cosyvoice3_voice_generation_result(
                        lease, reference.read_bytes(), feature.read_bytes()
                    )
            elif snapshot.get("backend") == "fake-tts":
                result = fake_voice_generation_result(lease)
            else:
                raise ValueError("unsupported offline TTS backend")
        except Exception as exc:  # noqa: BLE001
            client.fail_voice_generation(
                worker_id,
                lease_id,
                str(exc),
                retryable=not isinstance(exc, ValueError),
            )
            return
        client.complete_voice_generation(worker_id, lease_id, result)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)


def _process_realtime_tts_operation(
    client: WorkerClient,
    worker_id: str,
    operation: dict[str, Any],
) -> None:
    snapshot = operation.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ValueError("realtime TTS operation snapshot is missing")
    try:
        if snapshot.get("backend") == "cosyvoice3-realtime":
            with tempfile.TemporaryDirectory(prefix="sovoice-realtime-tts-") as root:
                reference = Path(root) / "reference.wav"
                client.fetch_realtime_tts_reference(
                    worker_id, operation, reference
                )
                chunks = cosyvoice3_realtime_pcm_chunks(
                    snapshot, reference.read_bytes()
                )
                for chunk in chunks:
                    client.push_realtime_tts_chunk(worker_id, operation, chunk)
        elif snapshot.get("backend") == "fake-realtime-tts":
            for chunk in fake_realtime_pcm_chunks(snapshot):
                client.push_realtime_tts_chunk(worker_id, operation, chunk)
        else:
            raise RuntimeError("unsupported realtime TTS backend")
        client.complete_realtime_tts(worker_id, operation)
    except Exception as exc:  # noqa: BLE001
        try:
            client.fail_realtime_tts(worker_id, operation, str(exc))
        except Exception:  # noqa: BLE001
            pass


def _process_analysis_lease(
    client: WorkerClient,
    worker_id: str,
    lease: dict[str, Any],
    *,
    config: AppConfig | None = None,
    base_dir: Path | None = None,
) -> None:
    config = config or AppConfig()
    lease_id = str(lease["lease_id"])
    kind = str(lease.get("kind") or "")
    input_payload = lease.get("input")
    if not isinstance(input_payload, dict):
        raise ValueError("analysis lease input must be an object")
    summary_kind = str(lease.get("summary_kind") or "legacy")
    expected_input_fields = {"prompt"}
    if set(input_payload) != expected_input_fields:
        raise ValueError("analysis lease input contains a disallowed field")
    prompt = str(input_payload.get("prompt") or "")
    if not prompt.strip():
        raise ValueError("analysis lease prompt is empty")
    provider_spec = analysis_processing.analysis_provider_for_selection(
        config.analysis,
        lease.get("provider"),
        lease.get("model"),
    )
    expected_fingerprint = str(lease.get("provider_config_fingerprint") or "")
    if provider_spec.config_fingerprint != expected_fingerprint:
        raise RuntimeError("analysis provider configuration does not match Hub lease")
    client.heartbeat(
        worker_id,
        [lease_id],
        0,
        provider_spec.capability,
    )
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=_heartbeat_lease,
        args=(
            client,
            worker_id,
            lease_id,
            heartbeat_stop,
            provider_spec.capability,
        ),
        daemon=True,
    )
    heartbeat.start()
    started = monotonic()
    try:
        allowed_template_ids: set[str] | None = None
        if kind == "analysis_route":
            allowed_values = lease.get("allowed_template_ids")
            if (
                not isinstance(allowed_values, list)
                or not allowed_values
                or any(
                    not isinstance(value, str)
                    or not value.strip()
                    or value != value.strip()
                    for value in allowed_values
                )
                or len(set(allowed_values)) != len(allowed_values)
            ):
                raise ValueError(
                    "analysis route lease allowed_template_ids must be a "
                    "non-empty list of unique non-empty strings"
                )
            allowed_template_ids = set(allowed_values)
        output = provider_spec.execute(
            prompt,
            effort="medium" if kind == "analysis_route" else "xhigh",
            secret_resolver=secret_store_manager(
                base_dir or Path.cwd(), config
            ).get,
        )
        execution_ms = max(0, int((monotonic() - started) * 1000))
        if kind == "analysis_route":
            assert allowed_template_ids is not None
            completion_payload = analysis_processing.parse_route_output(
                output,
                allowed_template_ids,
            )
        elif kind == "analysis_generate":
            result = analysis_processing.parse_generation_output(output)
            if summary_kind in {"retelling", "standard", "chapter"}:
                analysis_processing.validate_generation_result(result)
            completion_payload = result
        else:
            raise ValueError(f"unsupported analysis lease kind: {kind}")
    except Exception as exc:  # noqa: BLE001
        execution_ms = max(0, int((monotonic() - started) * 1000))
        failure_message = str(exc)
        print(
            f"analysis worker failed worker={worker_id} lease={lease_id} "
            f"kind={kind} summary={summary_kind}: {failure_message}",
            file=sys.stderr,
        )

        def submit_failure() -> object:
            return client.fail_analysis(
                worker_id,
                lease_id,
                failure_message,
                execution_ms,
            )

        _retry_analysis_request(submit_failure, heartbeat_stop)
    else:
        def submit_completion() -> None:
            if kind == "analysis_route":
                client.complete_analysis_route(
                    worker_id,
                    lease_id,
                    str(completion_payload),
                    execution_ms,
                )
            else:
                client.complete_analysis_generation(
                    worker_id,
                    lease_id,
                    completion_payload,
                    execution_ms,
                )

        _retry_analysis_request(submit_completion, heartbeat_stop)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)


def _heartbeat_voice_lease(
    heartbeat: Callable[[str, str], None],
    worker_id: str,
    lease_id: str,
    stop: Event,
) -> None:
    retry_delay = min(
        WORKER_POLL_INTERVAL_SECONDS,
        WORKER_MAX_RECONNECT_SECONDS,
    )
    while not stop.wait(WORKER_HEARTBEAT_INTERVAL_SECONDS):
        while True:
            try:
                heartbeat(worker_id, lease_id)
            except TransientWorkerRequestError:
                if stop.wait(retry_delay):
                    return
                retry_delay = min(
                    retry_delay * 2,
                    WORKER_MAX_RECONNECT_SECONDS,
                )
                continue
            except (RuntimeError, sqlite3.OperationalError):
                return
            retry_delay = min(
                WORKER_POLL_INTERVAL_SECONDS,
                WORKER_MAX_RECONNECT_SECONDS,
            )
            break


@lru_cache(maxsize=1)
def _load_qwen_voice_design_model(model: str, revision: str) -> Any:
    from mlx_audio.tts.utils import load

    return load(model, revision=revision)


def _release_qwen_voice_design_model() -> None:
    import mlx.core as mx

    _load_qwen_voice_design_model.cache_clear()
    mx.clear_cache()


def qwen_voice_design_result(lease: dict[str, Any]) -> dict[str, Any]:
    import mlx.core as mx
    import numpy as np

    model_name = str(lease.get("model") or "").strip()
    model_revision = str(lease.get("model_revision") or "").strip()
    payload = lease.get("input")
    if not model_name or not model_revision:
        raise ValueError("voice design lease must pin model and revision")
    if not isinstance(payload, dict):
        raise ValueError("voice design lease input is invalid")
    description = str(payload.get("description") or "").strip()
    preview_text = str(payload.get("preview_text") or "").strip()
    language = str(payload.get("language") or "").strip()
    config_version = str(payload.get("config_version") or "").strip()
    seed = payload.get("seed")
    if not description or not preview_text or not config_version:
        raise ValueError("voice design lease input is incomplete")
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise ValueError("voice design seed is invalid")
    language_name = {"zh": "Chinese", "en": "English", "mixed": "auto"}.get(
        language
    )
    if language_name is None:
        raise ValueError("voice design language is invalid")

    model = _load_qwen_voice_design_model(model_name, model_revision)
    mx.random.seed(seed)
    generated = list(
        model.generate_voice_design(
            text=preview_text,
            instruct=description,
            language=language_name,
            temperature=0.9,
            max_tokens=4096,
            top_k=50,
            top_p=1.0,
            repetition_penalty=1.05,
            stream=False,
        )
    )
    if not generated:
        raise RuntimeError("Qwen VoiceDesign produced no audio")
    if any(int(item.sample_rate) != 24_000 for item in generated):
        raise RuntimeError("Qwen VoiceDesign must produce native 24 kHz audio")
    audio = np.concatenate(
        [np.asarray(item.audio, dtype=np.float32).reshape(-1) for item in generated]
    )
    if not audio.size or not np.isfinite(audio).all():
        raise RuntimeError("Qwen VoiceDesign produced invalid audio")
    if not VOICE_DESIGN_PREVIEW_MIN_FRAMES <= audio.size <= VOICE_DESIGN_PREVIEW_MAX_FRAMES:
        raise RuntimeError(
            "Qwen VoiceDesign preview must be approximately 8 to 12 seconds"
        )
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    output = BytesIO()
    with wave.open(output, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24_000)
        handle.writeframes(pcm)
    return {
        "audio_base64": base64.b64encode(output.getvalue()).decode("ascii"),
        "format": "wav",
        "sample_rate": 24_000,
        "channels": 1,
        "sample_width": 2,
        "model": model_name,
        "model_revision": model_revision,
        "config_version": config_version,
        "seed": seed,
    }


def _process_voice_design_candidate_lease(
    client: WorkerClient,
    worker_id: str,
    lease: dict[str, Any],
) -> None:
    lease_id = str(lease["lease_id"])
    client.heartbeat_voice_design_candidate(worker_id, lease_id)
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=_heartbeat_voice_lease,
        args=(
            client.heartbeat_voice_design_candidate,
            worker_id,
            lease_id,
            heartbeat_stop,
        ),
        daemon=True,
    )
    heartbeat.start()
    release_model = int(lease.get("ordinal") or 0) == 3
    try:
        try:
            result = qwen_voice_design_result(lease)
        except Exception as exc:  # noqa: BLE001
            release_model = True
            failure_message = str(exc)
            _retry_analysis_request(
                lambda: client.fail_voice_design_candidate(
                    worker_id, lease_id, failure_message
                ),
                heartbeat_stop,
            )
        else:
            try:
                _retry_analysis_request(
                    lambda: client.complete_voice_design_candidate(
                        worker_id, lease_id, result
                    ),
                    heartbeat_stop,
                )
            except Exception:
                release_model = True
                raise
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)
        if release_model:
            _release_qwen_voice_design_model()


def _process_voice_design_validation_lease(
    client: WorkerClient,
    worker_id: str,
    lease: dict[str, Any],
    *,
    config: AppConfig,
    base_dir: Path | None = None,
) -> None:
    lease_id = str(lease["lease_id"])
    capability = analysis_processing.analysis_worker_capability(
        lease.get("provider"),
        str(lease.get("provider_config_fingerprint") or ""),
    )
    def validation_heartbeat(
        current_worker_id: str, current_lease_id: str
    ) -> None:
        client.heartbeat_voice_design_validation(
            current_worker_id,
            current_lease_id,
            capability,
        )

    validation_heartbeat(worker_id, lease_id)
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=_heartbeat_voice_lease,
        args=(
            validation_heartbeat,
            worker_id,
            lease_id,
            heartbeat_stop,
        ),
        daemon=True,
    )
    heartbeat.start()
    try:
        provider_spec = analysis_processing.analysis_provider_for_selection(
            config.analysis,
            lease.get("provider"),
            lease.get("model"),
        )
        if (
            provider_spec.config_fingerprint
            != str(lease.get("provider_config_fingerprint") or "")
        ):
            raise RuntimeError(
                "voice design validation provider configuration does not match Hub lease"
            )
        prompt = build_validation_prompt(lease)
        output = provider_spec.execute(
            prompt,
            effort="medium",
            secret_resolver=secret_store_manager(
                base_dir or Path.cwd(), config
            ).get,
        )
        result = parse_validation_output(output)
    except Exception as exc:  # noqa: BLE001
        failure_message = str(exc)
        _retry_analysis_request(
            lambda: client.fail_voice_design_validation(
                worker_id, lease_id, failure_message
            ),
            heartbeat_stop,
        )
    else:
        _retry_analysis_request(
            lambda: client.complete_voice_design_validation(
                worker_id, lease_id, result
            ),
            heartbeat_stop,
        )
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)


def process_realtime_operation(
    client: WorkerClient,
    config: AppConfig,
    worker_id: str,
    operation: dict[str, Any],
) -> None:
    heartbeat_stop = Event()
    kind = str(operation.get("kind") or "")
    session_id = str(operation.get("session_id") or "")
    backend: Any = None
    unpin_session: Any = None
    failed = True

    def heartbeat() -> None:
        while not heartbeat_stop.wait(WORKER_HEARTBEAT_INTERVAL_SECONDS):
            _run_relay_janitor_safely(client)
            try:
                client.heartbeat_realtime(worker_id, str(operation["lease_id"]))
            except Exception:  # noqa: BLE001
                return

    heartbeat_thread = Thread(target=heartbeat, daemon=True)
    heartbeat_thread.start()
    with tempfile.TemporaryDirectory(prefix="sovoice-realtime-worker-") as temp_dir:
        audio_path = Path(temp_dir) / "recording.wav"
        try:
            backend = build_backend(config.asr)
            pin_session = getattr(backend, "_pin_realtime_session", None)
            unpin_session = getattr(backend, "_unpin_realtime_session", None)
            if kind == "partial" and session_id and callable(pin_session):
                pin_session(session_id, SESSION_TIMEOUT_SECONDS)
            client.fetch_realtime_audio(worker_id, operation, audio_path)
            segments = backend.transcribe(
                audio_path,
                language=config.asr.mlx_audio.language,
            )
            transcript = "\n".join(
                segment.text.strip() for segment in segments if segment.text.strip()
            )
            if kind == "partial":
                result = {"text": transcript}
            else:
                align_text = getattr(backend, "align_text", None)
                aligner_revision = str(
                    getattr(backend, "aligner_revision", None)
                    or getattr(backend, "forced_aligner_name", None)
                    or ""
                ).strip()
                model_revision = str(
                    getattr(backend, "model_revision", None)
                    or getattr(backend, "model_name", None)
                    or backend.name
                )
                if not callable(align_text) or not aligner_revision:
                    raise RuntimeError(
                        "realtime finalization requires an available forced aligner"
                    )
                segments = align_text(
                    audio_path,
                    transcript,
                    language=config.asr.mlx_audio.language,
                )
                segments = prepare_subtitle_segments(segments)
                srt_path = Path(temp_dir) / "transcript.srt"
                write_srt(segments, srt_path)
                result = {
                    "main_transcript": transcript + ("\n" if transcript else ""),
                    "srt": srt_path.read_text(encoding="utf-8"),
                    "provenance": {
                        "backend": backend.name,
                        "model_revision": model_revision,
                        "aligner_revision": aligner_revision,
                    },
                }
            client.complete_realtime(worker_id, operation, result)
            failed = False
        except Exception as exc:  # noqa: BLE001
            print(
                f"realtime operation failed kind={kind or '<unknown>'} "
                f"session={session_id or '<unknown>'}: {exc}",
                file=sys.stderr,
            )
            client.fail_realtime(worker_id, operation, str(exc))
        finally:
            if (
                session_id
                and callable(unpin_session)
                and (kind == "final" or failed)
            ):
                unpin_session(session_id)
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)


def process_atomic_operation(
    client: WorkerClient,
    config: AppConfig,
    base_dir: Path,
    worker_id: str,
    operation: dict[str, Any],
) -> None:
    heartbeat_stop = Event()

    def heartbeat() -> None:
        while not heartbeat_stop.wait(WORKER_HEARTBEAT_INTERVAL_SECONDS):
            try:
                client.heartbeat_atomic(worker_id, str(operation["lease_id"]))
            except Exception:  # noqa: BLE001
                return

    heartbeat_thread = Thread(target=heartbeat, daemon=True)
    heartbeat_thread.start()
    with tempfile.TemporaryDirectory(prefix="sovoice-atomic-worker-") as temp_dir:
        audio_path = Path(temp_dir) / "input.audio"
        try:
            client.fetch_atomic_audio(worker_id, operation, audio_path)
            input_payload = operation.get("input")
            if not isinstance(input_payload, dict):
                raise ValueError("atomic operation input must be an object")
            kind = str(operation.get("kind") or "")
            operation_config = deepcopy(config)
            dictionary = input_payload.get("dictionary")
            if isinstance(dictionary, dict):
                operation_config.dictionary.terms.update(
                    {str(key): str(value) for key, value in dictionary.items()}
                )
            if kind == "transcribe":
                result = transcribe_file(
                    base_dir=base_dir,
                    config=operation_config,
                    media_file=audio_path,
                    asr_override=input_payload.get("asr"),
                )
            elif kind == "align":
                result = align_file_text(
                    config=operation_config,
                    audio_file=audio_path,
                    text=str(input_payload.get("text") or ""),
                    asr_override=input_payload.get("asr"),
                    language=input_payload.get("language"),
                )
            else:
                raise ValueError(f"unsupported atomic operation kind: {kind}")
            client.complete_atomic(worker_id, operation, result)
        except Exception as exc:  # noqa: BLE001
            client.fail_atomic(worker_id, operation, str(exc))
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=WORKER_HEARTBEAT_INTERVAL_SECONDS + 1)


class _RecoveredLeaseKeepalive:
    def __init__(
        self,
        client: WorkerClient,
        worker_id: str,
        lease_groups: RecoveredLeaseGroups,
    ) -> None:
        self.client = client
        self.worker_id = worker_id
        self.leases: dict[RecoveredLeaseNamespace, set[str]] = {
            namespace: set(lease_ids)
            for namespace, lease_ids in lease_groups.items()
        }
        self.lock = RLock()
        self.stop_event = Event()
        self.failures: dict[tuple[RecoveredLeaseNamespace, str], Exception] = {}
        with self.lock:
            self._renew_all_locked(record_terminal=True)
        self.thread = Thread(target=self._run, daemon=True)
        self.thread.start()

    def take(self, namespace: RecoveredLeaseNamespace, lease_id: str) -> None:
        with self.lock:
            self._renew_all_locked(record_terminal=True)
            self._raise_lease_failure_locked(namespace, lease_id)
            self.leases[namespace].discard(lease_id)

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join()

    def _renew_all_locked(self, *, record_terminal: bool) -> bool:
        renewed = False
        for namespace, lease_ids in self.leases.items():
            for lease_id in sorted(lease_ids):
                try:
                    heartbeat_ids: RecoveredLeaseGroups = {
                        key: [lease_id] if key == namespace else []
                        for key in self.leases
                    }
                    self.client.heartbeat_recovered(
                        self.worker_id,
                        heartbeat_ids,
                    )
                    renewed = True
                except TransientWorkerRequestError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if not record_terminal:
                        raise
                    self.failures[(namespace, lease_id)] = exc
                    lease_ids.discard(lease_id)
        return renewed

    def _raise_lease_failure_locked(
        self, namespace: RecoveredLeaseNamespace, lease_id: str
    ) -> None:
        failure = self.failures.get((namespace, lease_id))
        if failure is not None:
            raise failure

    def _run(self) -> None:
        retry_delay = WORKER_POLL_INTERVAL_SECONDS
        while not self.stop_event.wait(WORKER_HEARTBEAT_INTERVAL_SECONDS):
            while not self.stop_event.is_set():
                try:
                    with self.lock:
                        if not self._renew_all_locked(record_terminal=True):
                            return
                    break
                except TransientWorkerRequestError:
                    if self.stop_event.wait(retry_delay):
                        return
                    retry_delay = min(retry_delay * 2, WORKER_MAX_RECONNECT_SECONDS)
            retry_delay = WORKER_POLL_INTERVAL_SECONDS


def _has_relay_recovery_deadline(lease: dict[str, Any]) -> bool:
    payload = lease.get("input")
    source = payload.get("source") if isinstance(payload, dict) else None
    return bool(
        isinstance(source, dict) and source.get("relay_recovery_expires_at")
    )


def run_worker_loop(
    *,
    client: WorkerClient,
    pipeline: Pipeline,
    descriptor: dict[str, Any],
    stop: Event,
) -> None:
    worker_id = str(descriptor["worker_id"])
    voice_profile_enabled = VOICE_PROFILE_CAPABILITY in descriptor.get("capabilities", [])
    voice_generation_enabled = OFFLINE_TTS_CAPABILITY in descriptor.get("capabilities", [])
    voice_design_validation_enabled = any(
        str(capability).startswith("analysis.")
        for capability in descriptor.get("capabilities", [])
    )
    voice_design_candidate_enabled = VOICE_DESIGN_CAPABILITY in descriptor.get(
        "capabilities", []
    )
    realtime_tts_enabled = REALTIME_TTS_CAPABILITY in descriptor.get(
        "capabilities", []
    )
    atomic_enabled = bool(
        {"transcribe", "align"} & set(descriptor.get("capabilities", []))
    )
    reconnect_delay = WORKER_POLL_INTERVAL_SECONDS
    next_recovery_cleanup = 0.0
    while not stop.is_set():
        recovered_keepalive: _RecoveredLeaseKeepalive | None = None
        try:
            registration = client.register(descriptor)
            namespace_config: dict[
                RecoveredLeaseNamespace, _LeaseNamespaceConfig
            ] = {
                RecoveredLeaseNamespace.ATOMIC: _LeaseNamespaceConfig(
                    registration="atomic_leases",
                    enabled=callable(getattr(client, "claim_atomic", None))
                    and atomic_enabled,
                    claim=None,
                    claim_priority=99,
                    process=lambda lease: process_atomic_operation(
                        client,
                        pipeline.config,
                        pipeline.base_dir,
                        worker_id,
                        lease,
                    ),
                ),
                RecoveredLeaseNamespace.MEDIA: _LeaseNamespaceConfig(
                    registration="leases",
                    enabled=True,
                    claim=None,
                    claim_priority=99,
                    process=lambda lease: _process_worker_lease(
                        client, pipeline, worker_id, lease
                    ),
                ),
                RecoveredLeaseNamespace.VOICE_PROFILE: _LeaseNamespaceConfig(
                    registration="voice_profile_leases",
                    enabled=voice_profile_enabled,
                    claim=(
                        client.claim_voice_profile if voice_profile_enabled else None
                    ),
                    claim_priority=2,
                    process=lambda lease: _process_voice_profile_lease(
                        client,
                        worker_id,
                        lease,
                        config=pipeline.config,
                    ),
                ),
                RecoveredLeaseNamespace.VOICE_GENERATION: _LeaseNamespaceConfig(
                    registration="voice_generation_leases",
                    enabled=voice_generation_enabled,
                    claim=(
                        client.claim_voice_generation
                        if voice_generation_enabled
                        else None
                    ),
                    claim_priority=3,
                    process=lambda lease: _process_voice_generation_lease(
                        client, worker_id, lease
                    ),
                ),
                RecoveredLeaseNamespace.VOICE_DESIGN_VALIDATION: _LeaseNamespaceConfig(
                    registration="voice_design_validation_leases",
                    enabled=voice_design_validation_enabled,
                    claim=(
                        client.claim_voice_design_validation
                        if voice_design_validation_enabled
                        else None
                    ),
                    claim_priority=0,
                    process=lambda lease: _process_voice_design_validation_lease(
                        client,
                        worker_id,
                        lease,
                        config=pipeline.config,
                        base_dir=pipeline.base_dir,
                    ),
                ),
                RecoveredLeaseNamespace.VOICE_DESIGN_CANDIDATE: _LeaseNamespaceConfig(
                    registration="voice_design_leases",
                    enabled=voice_design_candidate_enabled,
                    claim=(
                        client.claim_voice_design_candidate
                        if voice_design_candidate_enabled
                        else None
                    ),
                    claim_priority=1,
                    process=lambda lease: _process_voice_design_candidate_lease(
                        client,
                        worker_id,
                        lease,
                    ),
                ),
            }
            claimable = tuple(
                sorted(
                    (
                        config
                        for config in namespace_config.values()
                        if config.claim is not None
                    ),
                    key=lambda config: config.claim_priority,
                )
            )
            active_by_namespace: dict[
                RecoveredLeaseNamespace, list[dict[str, Any]]
            ] = {}
            for namespace, config in namespace_config.items():
                pending = registration.get(config.registration)
                active_by_namespace[namespace] = (
                    [lease for lease in pending if isinstance(lease, dict)]
                    if config.enabled and isinstance(pending, list)
                    else []
                )
            active_by_namespace[RecoveredLeaseNamespace.VOICE_PROFILE].sort(
                key=lambda lease: not _has_relay_recovery_deadline(lease)
            )
            if any(active_by_namespace.values()):
                recovered_keepalive = _RecoveredLeaseKeepalive(
                    client,
                    worker_id,
                    {
                        namespace: [str(lease["lease_id"]) for lease in leases]
                        for namespace, leases in active_by_namespace.items()
                    },
                )
            reconnect_delay = WORKER_POLL_INTERVAL_SECONDS
            while not stop.is_set():
                current_time = monotonic()
                if current_time >= next_recovery_cleanup:
                    pipeline.cleanup_expired_transients()
                    next_recovery_cleanup = current_time + WORKER_RECOVERY_CLEANUP_INTERVAL_SECONDS
                _run_relay_janitor_safely(client)
                voice_leases = active_by_namespace[
                    RecoveredLeaseNamespace.VOICE_PROFILE
                ]
                if voice_leases and _has_relay_recovery_deadline(voice_leases[0]):
                    lease = voice_leases.pop(0)
                    if recovered_keepalive is not None:
                        recovered_keepalive.take(
                            RecoveredLeaseNamespace.VOICE_PROFILE,
                            str(lease["lease_id"]),
                        )
                    namespace_config[
                        RecoveredLeaseNamespace.VOICE_PROFILE
                    ].process(lease)
                    continue
                recovered_namespace = next(
                    (
                        namespace
                        for namespace in namespace_config
                        if active_by_namespace[namespace]
                    ),
                    None,
                )
                if recovered_namespace is not None:
                    lease = active_by_namespace[recovered_namespace].pop(0)
                    if recovered_keepalive is not None:
                        recovered_keepalive.take(recovered_namespace, str(lease["lease_id"]))
                    namespace_config[recovered_namespace].process(lease)
                    continue
                if realtime_tts_enabled:
                    realtime_claim = client.claim_realtime_top_tier(worker_id)
                else:
                    realtime_operation = client.claim_realtime(worker_id)
                    realtime_claim = (
                        {
                            "kind": REALTIME_ASR,
                            "operation": realtime_operation,
                        }
                        if realtime_operation is not None
                        else None
                    )
                if realtime_claim is not None:
                    operation = realtime_claim["operation"]
                    if realtime_claim["kind"] == REALTIME_TTS:
                        client.heartbeat(
                            worker_id,
                            [],
                            0,
                            REALTIME_TTS_CAPABILITY,
                        )
                        _process_realtime_tts_operation(client, worker_id, operation)
                        client.heartbeat(
                            worker_id,
                            [],
                            1,
                            REALTIME_TTS_CAPABILITY,
                        )
                    else:
                        client.heartbeat(
                            worker_id,
                            [],
                            0,
                            REALTIME_ASR,
                        )
                        process_realtime_operation(
                            client,
                            pipeline.config,
                            worker_id,
                            operation,
                        )
                    continue
                claim_atomic = getattr(client, "claim_atomic", None)
                atomic_operation = (
                    claim_atomic(worker_id)
                    if atomic_enabled and callable(claim_atomic)
                    else None
                )
                if atomic_operation is not None:
                    client.heartbeat(
                        worker_id,
                        [],
                        0,
                        "transcribe",
                    )
                    process_atomic_operation(
                        client,
                        pipeline.config,
                        pipeline.base_dir,
                        worker_id,
                        atomic_operation,
                    )
                    client.heartbeat(
                        worker_id,
                        [],
                        1,
                        "transcribe",
                    )
                    continue
                claimed_special = False
                for config in claimable:
                    lease = config.claim(worker_id) if config.claim is not None else None
                    if lease is None:
                        continue
                    config.process(lease)
                    claimed_special = True
                    break
                if claimed_special:
                    continue
                lease = client.claim(worker_id)
                if lease is None:
                    client.heartbeat(worker_id, [], 1)
                    stop.wait(WORKER_POLL_INTERVAL_SECONDS)
                    continue
                _process_worker_lease(client, pipeline, worker_id, lease)
        except Exception as exc:  # noqa: BLE001
            if stop.is_set():
                return
            print(f"worker reconnecting after error: {exc}")
            stop.wait(reconnect_delay)
            reconnect_delay = min(
                reconnect_delay * 2,
                WORKER_MAX_RECONNECT_SECONDS,
            )
        finally:
            if recovered_keepalive is not None:
                recovered_keepalive.stop()


def run_remote_worker(
    *,
    base_dir: Path,
    config: AppConfig,
    hub_url: str,
    worker_id: str,
    credential: str | None,
) -> None:
    client = HubWorkerClient(
        hub_url,
        credential,
        relay_temp_root=base_dir / ".sovoice-relay-temporary",
    )
    descriptor = build_worker_descriptor(config, worker_id=worker_id, mode="remote")
    pipeline = Pipeline(base_dir=base_dir, config=config)
    run_worker_loop(
        client=client,
        pipeline=pipeline,
        descriptor=descriptor,
        stop=Event(),
    )
