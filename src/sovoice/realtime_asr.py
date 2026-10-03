from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
import time
from typing import Any
from uuid import uuid4
import wave

from .media_workflow import transcript_text_from_srt
from .request_context import (
    ensure_request_correlation_schema,
    record_resource_correlation,
)
from .sqlite_connection import connect_sqlite
from .worker_failures import GENERIC_WORKER_FAILURE_MESSAGE


SESSION_TIMEOUT_SECONDS = 120
OPERATION_LEASE_SECONDS = 60
OPERATION_WAIT_SECONDS = 120
MAX_SESSION_BYTES = 64 * 1024 * 1024
MAX_CHUNK_BYTES = 16 * 1024 * 1024
MAX_CHUNK_DURATION_MS = 10_000
PARTIAL_INTERVAL_MS = 3_000
_SRT_TIMELINE_RE = re.compile(
    r"^(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})\s+-->\s+"
    r"(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})$"
)


class RealtimeError(RuntimeError):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        status: int = 409,
        expected_sequence: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status
        self.expected_sequence = expected_sequence
        self.retryable = retryable


class RealtimeStore:
    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = workspace_dir
        self.root = workspace_dir / "realtime"
        self.root.mkdir(parents=True, exist_ok=True)
        self.database_path = workspace_dir / "media.sqlite3"
        self._ensure_schema()
        self._reconcile_files()

    def create(self, worker_id: str, *, content_type: str, owner_id: str) -> dict[str, Any]:
        worker_id = str(worker_id or "").strip()
        if not worker_id:
            raise ValueError("worker_id is required")
        if content_type not in {"audio/wav", "audio/x-wav"}:
            raise ValueError("content_type must be audio/wav")
        now = _now()
        expires = (datetime.fromisoformat(now) + timedelta(seconds=SESSION_TIMEOUT_SECONDS)).isoformat()
        session_id = uuid4().hex
        recording_id = uuid4().hex
        session_dir = self.root / session_id
        session_dir.mkdir()
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._expire(connection, now)
                worker = connection.execute(
                    "SELECT capabilities_json, model_revisions_json, heartbeat_expires_at FROM media_workers WHERE worker_id = ?",
                    (worker_id,),
                ).fetchone()
                if worker is None:
                    raise RealtimeError("worker_not_found", "worker not found", status=404)
                capabilities = json.loads(str(worker["capabilities_json"] or "[]"))
                if not {"transcribe", "align", "realtime_asr"}.issubset(capabilities):
                    raise RealtimeError(
                        "worker_not_capable",
                        "worker must provide transcribe, align and realtime_asr capabilities",
                    )
                revisions = json.loads(str(worker["model_revisions_json"] or "{}"))
                if not str(revisions.get("realtime_backend") or "").strip():
                    raise RealtimeError(
                        "worker_not_capable",
                        "worker realtime backend provenance is missing",
                    )
                if str(worker["heartbeat_expires_at"] or "") <= now:
                    raise RealtimeError(
                        "worker_unavailable", "worker heartbeat has expired", status=503
                    )
                active = connection.execute(
                    "SELECT 1 FROM realtime_sessions WHERE worker_id = ? AND status IN ('active', 'finalizing')",
                    (worker_id,),
                ).fetchone()
                realtime_inference = connection.execute(
                    "SELECT 1 FROM realtime_operations WHERE worker_id = ? AND status IN ('pending', 'leased')",
                    (worker_id,),
                ).fetchone()
                if active is not None or realtime_inference is not None:
                    raise RealtimeError(
                        "worker_busy", "worker ASR slot is busy", status=429
                    )
                connection.execute(
                    """
                    INSERT INTO realtime_sessions (
                        session_id, worker_id, owner_id, content_type, status,
                        next_sequence, bytes_received, duration_ms, partial_revision,
                        created_at, updated_at, expires_at
                    ) VALUES (?, ?, ?, ?, 'active', 0, 0, 0, 0, ?, ?, ?)
                    """,
                    (session_id, worker_id, owner_id, content_type, now, now, expires),
                )
                record_resource_correlation(connection, "realtime_session", session_id, now)
                connection.execute(
                    "INSERT INTO recording_entries VALUES (?, ?, ?, 'recording', NULL, ?, ?)",
                    (recording_id, session_id, owner_id, now, now),
                )
                self._event(connection, session_id, "created", now)
        except Exception:
            shutil.rmtree(session_dir, ignore_errors=True)
            raise
        return self.get(session_id)

    def get(self, session_id: str, *, owner_id: str | None = None) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire(connection, _now())
            row = self._session(connection, session_id)
            self._require_owner(row, owner_id)
        payload = _session_payload(row)
        if payload["status"] == "completed":
            with self._connect() as connection:
                recording = connection.execute(
                    "SELECT recording_id, current_version FROM recording_entries WHERE realtime_session_id = ?",
                    (session_id,),
                ).fetchone()
                artifacts = connection.execute(
                    "SELECT kind, relative_path, sha256, size_bytes FROM recording_artifact_versions WHERE recording_id = ? AND version = ?",
                    (recording["recording_id"], recording["current_version"]),
                ).fetchall()
            try:
                if {str(item["kind"]) for item in artifacts} != {
                    "main_transcript",
                    "srt",
                }:
                    raise RealtimeError(
                        "artifact_integrity_failed",
                        "completed recording artifact set is incomplete",
                        status=500,
                    )
                verified = {
                    str(item["kind"]): self._verified_artifact(item)
                    for item in artifacts
                }
            except RealtimeError as exc:
                self._terminal(
                    session_id,
                    "failed",
                    "artifact_integrity_failed",
                    exc.detail,
                )
                raise
            paths = {kind: value[0] for kind, value in verified.items()}
            payload["result"] = {
                "authoritative": True,
                "recording_id": str(recording["recording_id"]),
                "version": int(recording["current_version"]),
                "main_transcript": verified["main_transcript"][1].decode("utf-8"),
                "srt": verified["srt"][1].decode("utf-8"),
                "artifacts": paths,
            }
        return payload

    def append(
        self,
        session_id: str,
        sequence: int,
        data: bytes,
        *,
        duration_ms: int | None,
        silence_boundary: bool,
        owner_id: str,
    ) -> dict[str, Any]:
        if sequence < 0:
            raise ValueError("sequence must be non-negative")
        if not data:
            raise ValueError("audio chunk must not be empty")
        if len(data) > MAX_CHUNK_BYTES:
            raise RealtimeError(
                "chunk_too_large", "audio chunk exceeds the upload limit", status=413
            )
        frame_count, frame_rate, measured_duration_ms = _wav_timing(data)
        if frame_count * 1000 > MAX_CHUNK_DURATION_MS * frame_rate:
            raise RealtimeError(
                "chunk_duration_too_long",
                "audio chunk duration must not exceed 10 seconds",
                status=413,
            )
        if duration_ms is not None and duration_ms != measured_duration_ms:
            raise ValueError(
                "X-Audio-Duration-Ms must equal the measured WAV duration"
            )
        duration_ms = measured_duration_ms
        digest = sha256(data).hexdigest()
        now = _now()
        should_transcribe = False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire(connection, now)
            row = self._session(connection, session_id)
            self._require_owner(row, owner_id)
            self._require_active(row)
            expected = int(row["next_sequence"])
            if sequence < expected:
                existing = connection.execute(
                    "SELECT sha256 FROM realtime_chunks WHERE session_id = ? AND sequence = ?",
                    (session_id, sequence),
                ).fetchone()
                if existing is not None and str(existing["sha256"]) == digest:
                    return {
                        "duplicate": True,
                        "next_sequence": expected,
                        "partial": _decoded_partial(row["partial_json"]),
                    }
                raise RealtimeError("duplicate_chunk_conflict", "sequence was already accepted with different audio")
            if sequence > expected:
                raise RealtimeError(
                    "sequence_gap",
                    f"expected sequence {expected}",
                    expected_sequence=expected,
                )
            in_flight = connection.execute(
                "SELECT 1 FROM realtime_operations WHERE session_id = ? AND status IN ('pending', 'leased')",
                (session_id,),
            ).fetchone()
            if in_flight is not None:
                raise RealtimeError(
                    "backpressure",
                    "previous realtime inference is still in progress",
                    status=429,
                )
            total_bytes = int(row["bytes_received"]) + len(data)
            if total_bytes > MAX_SESSION_BYTES:
                raise RealtimeError(
                    "session_too_large", "session audio limit exceeded", status=413
                )
            chunk_path = self.root / session_id / f"{sequence:08d}.wav"
            _write_atomic(chunk_path, data)
            total_duration = int(row["duration_ms"]) + duration_ms
            last_partial_ms = int(row["last_partial_ms"] or 0)
            should_transcribe = (
                total_duration - last_partial_ms >= PARTIAL_INTERVAL_MS
                or silence_boundary
            )
            connection.execute(
                "INSERT INTO realtime_chunks VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, sequence, digest, len(data), duration_ms, chunk_path.name),
            )
            connection.execute(
                """
                UPDATE realtime_sessions
                SET next_sequence = ?, bytes_received = ?, duration_ms = ?,
                    updated_at = ?, expires_at = ?
                WHERE session_id = ?
                """,
                (
                    expected + 1,
                    total_bytes,
                    total_duration,
                    now,
                    (datetime.fromisoformat(now) + timedelta(seconds=SESSION_TIMEOUT_SECONDS)).isoformat(),
                    session_id,
                ),
            )

        partial = None
        if should_transcribe:
            operation = self._enqueue_operation(session_id, "partial", sequence)
            partial = self._wait_operation(operation)
        return {"duplicate": False, "next_sequence": sequence + 1, "partial": partial}

    def finalize(
        self,
        session_id: str,
        *,
        owner_id: str,
    ) -> dict[str, Any]:
        operation_id: str | None = None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._session(connection, session_id)
            self._require_owner(row, owner_id)
            status = str(row["status"])
            if status == "completed":
                completed = True
            else:
                completed = False
                if status not in {"active", "finalizing"}:
                    self._require_active(row)
                if int(row["next_sequence"]) == 0:
                    raise RealtimeError("empty_session", "session has no audio", status=400)
                now = _now()
                if status == "active":
                    connection.execute(
                        "UPDATE realtime_sessions SET status = 'finalizing', updated_at = ? WHERE session_id = ?",
                        (now, session_id),
                    )
                operation_id = self._enqueue_operation_in_transaction(
                    connection,
                    session_id,
                    "final",
                    int(row["next_sequence"]) - 1,
                    now,
                )
        if completed:
            session = self.get(session_id, owner_id=owner_id)
            return {"session": session, "result": session["result"]}
        assert operation_id is not None
        result = self._wait_operation(operation_id)
        return {
            "session": self.get(session_id, owner_id=owner_id),
            "result": result,
        }

    def claim_operation(self, worker_id: str) -> dict[str, Any] | None:
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        lease_expires = (now_dt + timedelta(seconds=OPERATION_LEASE_SECONDS)).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE realtime_operations
                SET status = 'pending', lease_id = NULL, lease_expires_at = NULL
                WHERE status = 'leased' AND lease_expires_at <= ?
                  AND EXISTS (
                      SELECT 1 FROM realtime_sessions AS sessions
                      WHERE sessions.session_id = realtime_operations.session_id
                        AND sessions.status IN ('active', 'finalizing')
                  )
                """,
                (now,),
            )
            row = connection.execute(
                """
                SELECT operations.*
                FROM realtime_operations AS operations
                JOIN realtime_sessions AS sessions
                  ON sessions.session_id = operations.session_id
                WHERE operations.worker_id = ?
                  AND operations.status = 'pending'
                  AND sessions.status IN ('active', 'finalizing')
                ORDER BY operations.created_at
                LIMIT 1
                """,
                (worker_id,),
            ).fetchone()
            if row is None:
                return None
            lease_id = uuid4().hex
            connection.execute(
                "UPDATE realtime_operations SET status = 'leased', lease_id = ?, lease_expires_at = ?, updated_at = ? WHERE operation_id = ? AND status = 'pending'",
                (lease_id, lease_expires, now, row["operation_id"]),
            )
            return {
                "operation_id": str(row["operation_id"]),
                "session_id": str(row["session_id"]),
                "kind": str(row["kind"]),
                "lease_id": lease_id,
                "expires_at": lease_expires,
            }

    def operation_audio(
        self, worker_id: str, operation_id: str, lease_id: str
    ) -> Path:
        with self._connect() as connection:
            row = self._leased_operation(connection, worker_id, operation_id, lease_id)
            sequence = int(row["audio_sequence"])
        session_id = str(row["session_id"])
        output_name = f"operation-{operation_id}.wav"
        try:
            return self.assembled_audio(
                session_id,
                through_sequence=sequence,
                output_name=output_name,
            )
        except RealtimeError as exc:
            if exc.code == "stored_audio_invalid":
                (self.root / session_id / output_name).unlink(missing_ok=True)
                self._terminal(
                    session_id,
                    "failed",
                    "chunk_integrity_failed",
                    exc.detail,
                )
            raise

    def renew_operation(self, worker_id: str, lease_id: str) -> str:
        now_dt = datetime.now(UTC)
        expires = (now_dt + timedelta(seconds=OPERATION_LEASE_SECONDS)).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT operations.lease_expires_at
                FROM realtime_operations AS operations
                JOIN realtime_sessions AS sessions
                  ON sessions.session_id = operations.session_id
                WHERE operations.worker_id = ? AND operations.lease_id = ?
                  AND operations.status = 'leased'
                  AND sessions.status IN ('active', 'finalizing')
                """,
                (worker_id, lease_id),
            ).fetchone()
            if row is None or str(row["lease_expires_at"] or "") <= now_dt.isoformat():
                raise RealtimeError(
                    "lease_conflict", "realtime operation lease is not current"
                )
            connection.execute(
                """
                UPDATE realtime_operations
                SET lease_expires_at = ?, updated_at = ?
                WHERE worker_id = ? AND lease_id = ? AND status = 'leased'
                  AND EXISTS (
                      SELECT 1 FROM realtime_sessions AS sessions
                      WHERE sessions.session_id = realtime_operations.session_id
                        AND sessions.status IN ('active', 'finalizing')
                  )
                """,
                (expires, now_dt.isoformat(), worker_id, lease_id),
            )
        return expires

    def complete_operation(
        self,
        worker_id: str,
        operation_id: str,
        lease_id: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._leased_operation(connection, worker_id, operation_id, lease_id)
            session_id = str(row["session_id"])
            kind = str(row["kind"])
            session = self._session(connection, session_id)
            if kind == "partial":
                text = str(result.get("text") or "").strip()
                revision = int(session["partial_revision"]) + 1
                end_ms = int(session["duration_ms"])
                accepted = {
                    "revision": revision,
                    "operation": "replace",
                    "authoritative": False,
                    "range": {"start_ms": 0, "end_ms": end_ms},
                    "text": text,
                }
                connection.execute(
                    "UPDATE realtime_sessions SET partial_revision = ?, last_partial_ms = ?, partial_json = ?, updated_at = ? WHERE session_id = ? AND status = 'active'",
                    (revision, end_ms, json.dumps(accepted, ensure_ascii=False), now, session_id),
                )
            else:
                transcript = str(result.get("main_transcript") or "")
                srt = str(result.get("srt") or "")
                self._validate_final_provenance(connection, worker_id, result)
                audio_path = self.root / session_id / f"operation-{operation_id}.wav"
                try:
                    audio_duration_ms = _wav_file_duration_ms(audio_path)
                    _validate_final_srt(transcript, srt, audio_duration_ms)
                except (OSError, ValueError) as exc:
                    raise RealtimeError(
                        "invalid_worker_result",
                        f"final SRT validation failed: {exc}",
                        status=400,
                    ) from exc
                accepted = self._write_recording_version(
                    connection, session_id, transcript, srt, now
                )
                self._set_terminal(
                    connection,
                    session_id,
                    "completed",
                    "finalized",
                    None,
                    now,
                )
            connection.execute(
                "UPDATE realtime_operations SET status = 'completed', result_json = ?, updated_at = ? WHERE operation_id = ?",
                (json.dumps(accepted, ensure_ascii=False), now, operation_id),
            )
        (self.root / session_id / f"operation-{operation_id}.wav").unlink(
            missing_ok=True
        )
        return accepted

    def fail_operation(
        self, worker_id: str, operation_id: str, lease_id: str, message: str
    ) -> None:
        message = GENERIC_WORKER_FAILURE_MESSAGE
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._leased_operation(connection, worker_id, operation_id, lease_id)
            connection.execute(
                "UPDATE realtime_operations SET status = 'failed', error_message = ?, updated_at = ? WHERE operation_id = ?",
                (message, now, operation_id),
            )
            session_id = str(row["session_id"])
            self._set_terminal(
                connection,
                session_id,
                "failed",
                "worker_failed",
                message,
                now,
            )
        (self.root / session_id / f"operation-{operation_id}.wav").unlink(
            missing_ok=True
        )

    def cancel(self, session_id: str, *, owner_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._session(connection, session_id)
            self._require_owner(row, owner_id)
            if str(row["status"]) == "cancelled":
                return _session_payload(row)
            self._require_active(row)
            now = _now()
            self._set_terminal(
                connection,
                session_id,
                "cancelled",
                "client_cancelled",
                None,
                now,
            )
        return self.get(session_id, owner_id=owner_id)

    def _enqueue_operation(
        self, session_id: str, kind: str, audio_sequence: int
    ) -> str:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._enqueue_operation_in_transaction(
                connection, session_id, kind, audio_sequence, now
            )

    def _enqueue_operation_in_transaction(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        kind: str,
        audio_sequence: int,
        now: str,
    ) -> str:
        existing = connection.execute(
            "SELECT operation_id FROM realtime_operations WHERE session_id = ? AND kind = ? AND audio_sequence = ? AND status IN ('pending', 'leased', 'completed') ORDER BY created_at DESC LIMIT 1",
            (session_id, kind, audio_sequence),
        ).fetchone()
        if existing is not None:
            return str(existing["operation_id"])
        session = self._session(connection, session_id)
        expected_status = "active" if kind == "partial" else "finalizing"
        if str(session["status"]) != expected_status:
            raise RealtimeError(
                "session_not_active", f"session is {session['status']}"
            )
        operation_id = uuid4().hex
        connection.execute(
            "INSERT INTO realtime_operations (operation_id, session_id, worker_id, kind, audio_sequence, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
            (
                operation_id,
                session_id,
                session["worker_id"],
                kind,
                audio_sequence,
                now,
                now,
            ),
        )
        context = connection.execute(
            "SELECT request_id, correlation_id FROM request_resource_correlations "
            "WHERE resource_type = 'realtime_session' AND resource_id = ?",
            (session_id,),
        ).fetchone()
        record_resource_correlation(
            connection,
            "realtime_operation",
            operation_id,
            now,
            request_id=str(context["request_id"] or "") if context else None,
            correlation_id=str(context["correlation_id"] or "") if context else None,
        )
        return operation_id

    def _wait_operation(self, operation_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + OPERATION_WAIT_SECONDS
        while time.monotonic() < deadline:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT session_id, status, result_json, error_message FROM realtime_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
            if row is None:
                raise RealtimeError(
                    "operation_not_found", "realtime operation not found", status=404
                )
            status = str(row["status"])
            if status == "completed":
                result = json.loads(str(row["result_json"] or "{}"))
                return result if isinstance(result, dict) else {}
            if status == "failed":
                raise RealtimeError(
                    "worker_failed", str(row["error_message"] or "Worker failed"), status=500
                )
            time.sleep(0.02)
        completed = self._timeout_operation(operation_id)
        if completed is not None:
            return completed
        raise RealtimeError(
            "worker_timeout", "Worker response timed out", status=504
        )

    def _timeout_operation(self, operation_id: str) -> dict[str, Any] | None:
        timeout_at = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE realtime_operations SET status = 'failed', error_message = 'Worker response timed out', updated_at = ? WHERE operation_id = ? AND status IN ('pending', 'leased')",
                (timeout_at, operation_id),
            )
            row = connection.execute(
                "SELECT session_id, status, result_json, error_message FROM realtime_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise RealtimeError(
                    "operation_not_found", "realtime operation not found", status=404
                )
            if changed.rowcount == 1:
                self._set_terminal(
                    connection,
                    str(row["session_id"]),
                    "failed",
                    "worker_timeout",
                    "Worker response timed out",
                    timeout_at,
                )
                return None
            if str(row["status"]) == "completed":
                result = json.loads(str(row["result_json"] or "{}"))
                return result if isinstance(result, dict) else {}
            if str(row["status"]) == "failed":
                raise RealtimeError(
                    "worker_failed",
                    str(row["error_message"] or "Worker failed"),
                    status=500,
                )
        raise RealtimeError(
            "operation_conflict", "realtime operation changed state", status=409
        )

    @staticmethod
    def _validate_final_provenance(
        connection: sqlite3.Connection,
        worker_id: str,
        result: dict[str, Any],
    ) -> None:
        worker = connection.execute(
            "SELECT model_revisions_json FROM media_workers WHERE worker_id = ?",
            (worker_id,),
        ).fetchone()
        expected = json.loads(str(worker["model_revisions_json"] or "{}"))
        provenance = result.get("provenance")
        if not isinstance(provenance, dict):
            raise RealtimeError(
                "invalid_worker_result",
                "final result provenance is required",
                status=400,
            )
        actual = {
            "backend": str(provenance.get("backend") or ""),
            "model_revision": str(provenance.get("model_revision") or ""),
            "aligner_revision": str(provenance.get("aligner_revision") or ""),
        }
        required = {
            "backend": str(expected.get("realtime_backend") or ""),
            "model_revision": str(expected.get("transcribe") or ""),
            "aligner_revision": str(expected.get("align") or ""),
        }
        if not all(required.values()) or actual != required:
            raise RealtimeError(
                "invalid_worker_result",
                "final result provenance does not match the leased worker descriptor",
                status=400,
            )

    def _write_recording_version(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        transcript: str,
        srt: str,
        now: str,
    ) -> dict[str, Any]:
        recording = connection.execute(
            "SELECT recording_id, current_version FROM recording_entries WHERE realtime_session_id = ?",
            (session_id,),
        ).fetchone()
        if recording is None:
            raise RealtimeError(
                "recording_not_found", "recording result target not found", status=500
            )
        recording_id = str(recording["recording_id"])
        version = int(recording["current_version"] or 0) + 1
        session_dir = self.root / session_id
        artifacts: dict[str, str] = {}
        for kind, filename, content in (
            ("main_transcript", f"main_transcript.v{version}.txt", transcript),
            ("srt", f"transcript.v{version}.srt", srt),
        ):
            destination = session_dir / filename
            _write_atomic(destination, content.encode("utf-8"))
            relative = destination.relative_to(self.workspace_dir)
            data = destination.read_bytes()
            connection.execute(
                "INSERT INTO recording_artifact_versions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    recording_id,
                    version,
                    kind,
                    str(relative),
                    sha256(data).hexdigest(),
                    len(data),
                    now,
                ),
            )
            artifacts[kind] = str(relative)
        connection.execute(
            "UPDATE recording_entries SET status = 'completed', current_version = ?, updated_at = ? WHERE recording_id = ?",
            (version, now, recording_id),
        )
        return {
            "authoritative": True,
            "recording_id": recording_id,
            "version": version,
            "main_transcript": transcript,
            "srt": srt,
            "artifacts": artifacts,
        }

    @staticmethod
    def _leased_operation(
        connection: sqlite3.Connection,
        worker_id: str,
        operation_id: str,
        lease_id: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT operations.*
            FROM realtime_operations AS operations
            JOIN realtime_sessions AS sessions
              ON sessions.session_id = operations.session_id
            WHERE operations.operation_id = ? AND operations.worker_id = ?
              AND operations.lease_id = ? AND operations.status = 'leased'
              AND sessions.status IN ('active', 'finalizing')
            """,
            (operation_id, worker_id, lease_id),
        ).fetchone()
        if row is None or str(row["lease_expires_at"] or "") <= _now():
            raise RealtimeError(
                "lease_conflict", "realtime operation lease is not current"
            )
        return row

    def assembled_audio(
        self,
        session_id: str,
        *,
        through_sequence: int | None = None,
        output_name: str = "assembled.wav",
    ) -> Path:
        with self._connect() as connection:
            if through_sequence is None:
                rows = connection.execute(
                    "SELECT path, sha256, size_bytes, duration_ms FROM realtime_chunks WHERE session_id = ? ORDER BY sequence",
                    (session_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT path, sha256, size_bytes, duration_ms FROM realtime_chunks WHERE session_id = ? AND sequence <= ? ORDER BY sequence",
                    (session_id, through_sequence),
                ).fetchall()
        output_path = self.root / session_id / output_name
        params = None
        frames: list[bytes] = []
        for row in rows:
            chunk_path = self.root / session_id / str(row["path"])
            try:
                data = chunk_path.read_bytes()
                if len(data) != int(row["size_bytes"]):
                    raise ValueError("stored chunk size does not match its receipt record")
                if sha256(data).hexdigest() != str(row["sha256"]):
                    raise ValueError("stored chunk digest does not match its receipt record")
                _, _, duration_ms = _wav_timing(data)
                if duration_ms != int(row["duration_ms"]):
                    raise ValueError("stored chunk duration does not match its receipt record")
                with wave.open(io.BytesIO(data), "rb") as audio:
                    current = (
                        audio.getnchannels(),
                        audio.getsampwidth(),
                        audio.getframerate(),
                    )
                    frame_count = audio.getnframes()
                    payload = audio.readframes(frame_count + 1)
                    expected_bytes = current[0] * current[1] * frame_count
                    if len(payload) != expected_bytes:
                        raise ValueError("stored WAV audio payload is truncated")
            except (OSError, ValueError, wave.Error) as exc:
                raise RealtimeError(
                    "stored_audio_invalid",
                    f"stored realtime chunk {chunk_path.name} failed integrity validation: {exc}",
                    status=500,
                ) from exc
            if params is not None and current != params:
                raise RealtimeError(
                    "incompatible_audio",
                    "all WAV chunks must use the same format",
                    status=400,
                )
            params = current
            frames.append(payload)
        if params is None:
            raise RealtimeError("empty_session", "session has no audio", status=400)
        assembled = io.BytesIO()
        with wave.open(assembled, "wb") as output:
            output.setnchannels(params[0])
            output.setsampwidth(params[1])
            output.setframerate(params[2])
            output.writeframes(b"".join(frames))
        _write_atomic(output_path, assembled.getvalue())
        return output_path

    def _terminal(self, session_id: str, status: str, reason: str, error: str | None) -> None:
        now = _now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._set_terminal(
                connection, session_id, status, reason, error, now
            )

    def _set_terminal(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        status: str,
        reason: str,
        error: str | None,
        now: str,
    ) -> None:
        current = self._session(connection, session_id)
        already_set = (
            str(current["status"]) == status
            and str(current["terminal_reason"] or "") == reason
            and current["error_message"] == error
        )
        connection.execute(
            "UPDATE realtime_sessions SET status = ?, terminal_reason = ?, error_message = ?, updated_at = ? WHERE session_id = ?",
            (status, reason, error, now, session_id),
        )
        connection.execute(
            "UPDATE recording_entries SET status = ?, updated_at = ? WHERE realtime_session_id = ?",
            (status, now, session_id),
        )
        operation_status = "failed" if status == "failed" else "cancelled"
        connection.execute(
            """
            UPDATE realtime_operations
            SET status = ?, error_message = COALESCE(?, error_message),
                lease_id = NULL, lease_expires_at = NULL, updated_at = ?
            WHERE session_id = ? AND status IN ('pending', 'leased')
            """,
            (operation_status, error, now, session_id),
        )
        if not already_set:
            self._event(connection, session_id, status, now, error)

    def _expire(self, connection: sqlite3.Connection, now: str) -> None:
        rows = connection.execute(
            "SELECT session_id FROM realtime_sessions WHERE status = 'active' AND expires_at <= ?",
            (now,),
        ).fetchall()
        for row in rows:
            session_id = str(row["session_id"])
            self._set_terminal(
                connection,
                session_id,
                "timed_out",
                "session_timeout",
                None,
                now,
            )

    @staticmethod
    def _require_active(row: sqlite3.Row) -> None:
        if str(row["status"]) != "active":
            raise RealtimeError("session_not_active", f"session is {row['status']}")

    @staticmethod
    def _require_owner(row: sqlite3.Row, owner_id: str | None) -> None:
        if owner_id is not None and str(row["owner_id"]) != owner_id:
            raise RealtimeError(
                "session_not_found", "realtime session not found", status=404
            )

    @staticmethod
    def _session(connection: sqlite3.Connection, session_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM realtime_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise RealtimeError("session_not_found", "realtime session not found", status=404)
        return row

    @staticmethod
    def _event(connection: sqlite3.Connection, session_id: str, status: str, created_at: str, detail: str | None = None) -> None:
        connection.execute(
            "INSERT INTO realtime_session_events (event_id, session_id, status, detail, created_at) VALUES (?, ?, ?, ?, ?)",
            (uuid4().hex, session_id, status, detail, created_at),
        )

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _verified_artifact(self, row: sqlite3.Row) -> tuple[str, bytes]:
        relative_path = str(row["relative_path"])
        path = self.workspace_dir / relative_path
        try:
            data = path.read_bytes()
            if len(data) != int(row["size_bytes"]):
                raise ValueError("artifact size does not match its version record")
            if sha256(data).hexdigest() != str(row["sha256"]):
                raise ValueError("artifact digest does not match its version record")
            data.decode("utf-8")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise RealtimeError(
                "artifact_integrity_failed",
                f"completed recording artifact {path.name} failed integrity validation: {exc}",
                status=500,
            ) from exc
        return relative_path, data

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS realtime_sessions (
                    session_id TEXT PRIMARY KEY,
                    worker_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    next_sequence INTEGER NOT NULL,
                    bytes_received INTEGER NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    partial_revision INTEGER NOT NULL,
                    last_partial_ms INTEGER NOT NULL DEFAULT 0,
                    partial_json TEXT,
                    terminal_reason TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                DROP INDEX IF EXISTS realtime_worker_active;
                CREATE UNIQUE INDEX IF NOT EXISTS realtime_worker_slot
                    ON realtime_sessions(worker_id) WHERE status IN ('active', 'finalizing');
                CREATE TABLE IF NOT EXISTS realtime_chunks (
                    session_id TEXT NOT NULL REFERENCES realtime_sessions(session_id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    PRIMARY KEY (session_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS realtime_session_events (
                    event_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES realtime_sessions(session_id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    detail TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS realtime_operations (
                    operation_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES realtime_sessions(session_id) ON DELETE CASCADE,
                    worker_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('partial', 'final')),
                    audio_sequence INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    lease_id TEXT,
                    lease_expires_at TEXT,
                    result_json TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS realtime_operations_claim
                    ON realtime_operations(worker_id, status, created_at);
                CREATE TABLE IF NOT EXISTS recording_entries (
                    recording_id TEXT PRIMARY KEY,
                    realtime_session_id TEXT NOT NULL UNIQUE
                        REFERENCES realtime_sessions(session_id) ON DELETE CASCADE,
                    owner_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_version INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recording_artifact_versions (
                    recording_id TEXT NOT NULL REFERENCES recording_entries(recording_id) ON DELETE CASCADE,
                    version INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (recording_id, version, kind)
                );
                """
            )
            ensure_request_correlation_schema(connection)

    def _reconcile_files(self) -> None:
        with self._connect() as connection:
            chunk_paths = {
                self.root / str(row["session_id"]) / str(row["path"])
                for row in connection.execute(
                    "SELECT session_id, path FROM realtime_chunks"
                ).fetchall()
            }
            artifact_rows = connection.execute(
                """
                SELECT artifacts.relative_path, artifacts.sha256,
                       artifacts.size_bytes, entries.realtime_session_id
                FROM recording_artifact_versions AS artifacts
                JOIN recording_entries AS entries
                  ON entries.recording_id = artifacts.recording_id
                """
            ).fetchall()
            artifact_paths = {
                self.workspace_dir / str(row["relative_path"])
                for row in artifact_rows
            }
            missing = [path for path in [*chunk_paths, *artifact_paths] if not path.is_file()]
            if missing:
                now = _now()
                for path in missing:
                    try:
                        session_id = path.relative_to(self.root).parts[0]
                    except (ValueError, IndexError):
                        continue
                    session = self._session(connection, session_id)
                    if str(session["status"]) in {"active", "finalizing", "completed"}:
                        self._set_terminal(
                            connection,
                            session_id,
                            "failed",
                            "artifact_missing",
                            f"missing realtime artifact: {path.name}",
                            now,
                        )
            failed_sessions: set[str] = set()
            for artifact in artifact_rows:
                session_id = str(artifact["realtime_session_id"])
                if session_id in failed_sessions:
                    continue
                try:
                    self._verified_artifact(artifact)
                except RealtimeError as exc:
                    session = self._session(connection, session_id)
                    if str(session["status"]) in {"active", "finalizing", "completed"}:
                        self._set_terminal(
                            connection,
                            session_id,
                            "failed",
                            "artifact_integrity_failed",
                            exc.detail,
                            _now(),
                        )
                    failed_sessions.add(session_id)
        referenced = chunk_paths | artifact_paths
        for path in self.root.rglob("*"):
            if not path.is_file():
                continue
            if path.name.startswith(".") and path.name.endswith(".tmp"):
                path.unlink(missing_ok=True)
            elif (
                path.suffix in {".wav", ".txt", ".srt"}
                and path not in referenced
            ):
                path.unlink(missing_ok=True)


def _session_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": str(row["session_id"]),
        "worker_id": str(row["worker_id"]),
        "status": str(row["status"]),
        "next_sequence": int(row["next_sequence"]),
        "bytes_received": int(row["bytes_received"]),
        "duration_ms": int(row["duration_ms"]),
        "partial_revision": int(row["partial_revision"]),
        "partial": _decoded_partial(row["partial_json"]),
        "terminal_reason": row["terminal_reason"],
        "error_message": row["error_message"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "expires_at": str(row["expires_at"]),
    }


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _decoded_partial(value: Any) -> dict[str, Any] | None:
    if not value:
        return None
    decoded = json.loads(str(value))
    return decoded if isinstance(decoded, dict) else None


def _wav_timing(data: bytes) -> tuple[int, int, int]:
    _validate_pcm_wav_container(data)
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            if audio.getcomptype() != "NONE":
                raise ValueError("audio chunk must use uncompressed PCM WAV")
            frame_rate = audio.getframerate()
            if frame_rate <= 0:
                raise ValueError("WAV frame rate must be positive")
            frame_count = audio.getnframes()
            channels = audio.getnchannels()
            sample_width = audio.getsampwidth()
            if channels <= 0 or sample_width <= 0:
                raise ValueError("WAV channel count and sample width must be positive")
            expected_bytes = channels * sample_width * frame_count
            payload = audio.readframes(frame_count + 1)
            if len(payload) != expected_bytes:
                raise ValueError("WAV audio payload is truncated")
            return (
                frame_count,
                frame_rate,
                max(1, round(frame_count * 1000 / frame_rate)),
            )
    except (EOFError, wave.Error) as exc:
        raise ValueError("audio chunk must be a valid WAV file") from exc


def _validate_pcm_wav_container(data: bytes) -> None:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return
    declared_size = int.from_bytes(data[4:8], "little") + 8
    if declared_size > len(data):
        raise ValueError("WAV audio payload is truncated")
    if declared_size != len(data):
        raise ValueError("WAV container size does not match the uploaded payload")
    offset = 12
    while offset + 8 <= len(data):
        chunk_kind = data[offset : offset + 4]
        chunk_size = int.from_bytes(data[offset + 4 : offset + 8], "little")
        chunk_start = offset + 8
        chunk_end = chunk_start + chunk_size
        if chunk_end > len(data):
            raise ValueError("WAV audio payload is truncated")
        if chunk_kind == b"fmt ":
            if chunk_size < 2:
                raise ValueError("audio chunk must be a valid WAV file")
            if int.from_bytes(data[chunk_start : chunk_start + 2], "little") != 1:
                raise ValueError("audio chunk must use uncompressed PCM WAV")
            return
        offset = chunk_end + (chunk_size % 2)


def _wav_file_duration_ms(path: Path) -> int:
    try:
        with wave.open(str(path), "rb") as audio:
            frame_rate = audio.getframerate()
            if frame_rate <= 0:
                raise ValueError("WAV frame rate must be positive")
            return max(1, round(audio.getnframes() * 1000 / frame_rate))
    except (EOFError, wave.Error) as exc:
        raise ValueError("assembled audio must be a valid WAV file") from exc


def _validate_final_srt(transcript: str, srt: str, audio_duration_ms: int) -> None:
    if not transcript.strip():
        raise ValueError("transcript must not be empty")

    previous_end_ms = -1
    first_start_ms: int | None = None
    last_end_ms = 0
    blocks = re.split(r"\n\s*\n", srt.replace("\r\n", "\n").strip())
    for block in blocks:
        lines = block.splitlines()
        if (
            len(lines) < 3
            or not lines[0].strip().isdigit()
            or not any(line.strip() for line in lines[2:])
        ):
            raise ValueError("SRT cue must contain an index, timestamp, and text")
        timeline = _SRT_TIMELINE_RE.fullmatch(lines[1].strip())
        if timeline is None:
            raise ValueError("SRT cue timestamp is invalid")
        values = [int(value) for value in timeline.groups()]
        start_ms = (((values[0] * 60 + values[1]) * 60 + values[2]) * 1000) + values[3]
        end_ms = (((values[4] * 60 + values[5]) * 60 + values[6]) * 1000) + values[7]
        if end_ms <= start_ms:
            raise ValueError("SRT cue end must be after its start")
        if start_ms < previous_end_ms:
            raise ValueError("SRT cues must not overlap")
        if first_start_ms is None:
            first_start_ms = start_ms
        previous_end_ms = end_ms
        last_end_ms = end_ms

    if " ".join(transcript.split()) != " ".join(
        transcript_text_from_srt(srt).split()
    ):
        raise ValueError("transcript and SRT text must match")

    tolerance_ms = max(250, min(1000, round(audio_duration_ms * 0.1)))
    if first_start_ms is None:
        raise ValueError("SRT must contain at least one cue")
    if last_end_ms > audio_duration_ms + tolerance_ms:
        raise ValueError("SRT must not extend past the assembled audio duration")


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
