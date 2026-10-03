from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from .sqlite_connection import connect_sqlite
from .voice_profile_errors import VoiceProfileConflictError, VoiceProfileLeaseError
from .voice_profile_sources import VoiceSourceKind


class VoiceProfileLeaseStore:
    def __init__(
        self,
        database_path: Path,
        *,
        clock: Callable[[], datetime],
        audit: Callable[..., None],
        authorization_store: Any,
        profile_payload: Callable[[sqlite3.Connection, sqlite3.Row], dict[str, Any]],
        capability: str,
        lease_seconds: int,
    ) -> None:
        self.database_path = database_path
        self.clock = clock
        self.audit = audit
        self.authorization_store = authorization_store
        self.profile_payload = profile_payload
        self.capability = capability
        self.lease_seconds = lease_seconds

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def claim_profile(
        self, worker_id: str, worker: dict[str, Any]
    ) -> dict[str, Any] | None:
        worker_id = _required_text(worker_id, "worker_id")
        capabilities = worker.get("capabilities")
        slots = worker.get("slots")
        slot_capacity = worker.get("slot_capacity")
        model_revisions = worker.get("model_revisions")
        if not isinstance(capabilities, list) or self.capability not in capabilities:
            raise ValueError("Worker does not declare voice_profile_extraction capability")
        if not isinstance(slots, dict):
            return None
        available = slots.get(self.capability)
        if available is None and isinstance(slot_capacity, dict):
            # Older heartbeat payloads may omit the newly introduced Voice slot.
            available = slot_capacity.get(self.capability)
        if int(available or 0) < 1:
            return None
        worker_revision = (
            model_revisions.get(self.capability)
            if isinstance(model_revisions, dict)
            else None
        )
        if not isinstance(worker_revision, str) or not worker_revision.strip():
            raise ValueError(
                "Worker does not pin the voice_profile_extraction model revision"
            )
        worker_revision = worker_revision.strip()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.requeue_expired(connection)
        with self._connect() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                """
                SELECT j.*, p.authorization_id, p.purpose, p.source_json,
                       p.speaker_count, p.target_speaker_id, p.display_name,
                       p.voice_owner
                FROM voice_profile_jobs AS j
                JOIN voice_profiles AS p ON p.profile_id = j.profile_id
                WHERE j.status = 'queued' AND p.status = 'queued'
                ORDER BY j.created_at, j.job_id
                """
            ).fetchall()
            candidates: list[tuple[sqlite3.Row, Any, VoiceProfileConflictError | None]] = []
            for row in rows:
                if str(row["backend_revision"]) != worker_revision:
                    continue
                source = json.loads(str(row["source_json"]))
                bound_worker = str(source.get("worker_id") or "")
                if bound_worker and bound_worker != worker_id:
                    continue
                authorization = self.authorization_store.row(
                    connection, str(row["owner_id"]), str(row["authorization_id"])
                )
                snapshot = self.authorization_store.snapshot(authorization)
                try:
                    self.authorization_store.require_snapshot_current(
                        snapshot, str(row["purpose"])
                    )
                except VoiceProfileConflictError as exc:
                    candidates.append((row, snapshot, exc))
                else:
                    candidates.append((row, snapshot, None))
        for chosen, authorization_snapshot, validation_error in candidates:
            if validation_error is None:
                try:
                    self.authorization_store.verify_snapshot(
                        authorization_snapshot
                    )
                except VoiceProfileConflictError as exc:
                    validation_error = exc
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                now_dt = self.clock()
                now = now_dt.isoformat()
                self.requeue_expired(connection, now=now)
                media_schema = connection.execute(
                    """
                    SELECT 1 FROM sqlite_master
                    WHERE type = 'table' AND name = 'processing_stages'
                    """
                ).fetchone()
                if media_schema is not None:
                    media_active = connection.execute(
                        """
                        SELECT 1 FROM processing_stages
                        WHERE worker_id = ? AND status = 'leased'
                          AND lease_expires_at > ?
                        """,
                        (worker_id, now),
                    ).fetchone()
                    if media_active is not None:
                        return None
                active = connection.execute(
                    """
                    SELECT COUNT(*) AS count FROM voice_profile_jobs
                    WHERE worker_id = ? AND status = 'leased'
                      AND lease_expires_at > ?
                    """,
                    (worker_id, now),
                ).fetchone()
                if int(active["count"] if active is not None else 0) >= int(
                    available
                ):
                    return None
                if self._realtime_busy(connection, worker_id):
                    return None
                current = connection.execute(
                    """
                    SELECT j.*, p.authorization_id, p.purpose, p.source_json,
                           p.speaker_count, p.target_speaker_id, p.display_name,
                           p.voice_owner
                    FROM voice_profile_jobs AS j
                    JOIN voice_profiles AS p ON p.profile_id = j.profile_id
                    WHERE j.job_id = ? AND j.status = 'queued'
                      AND p.status = 'queued'
                    """,
                    (chosen["job_id"],),
                ).fetchone()
                if current is None or tuple(current) != tuple(chosen):
                    continue
                authorization = self.authorization_store.row(
                    connection,
                    str(current["owner_id"]),
                    str(current["authorization_id"]),
                )
                if (
                    self.authorization_store.snapshot(authorization)
                    != authorization_snapshot
                ):
                    continue
                try:
                    self.authorization_store.require_unchanged_current(
                        authorization,
                        authorization_snapshot,
                        str(current["purpose"]),
                    )
                except VoiceProfileConflictError as exc:
                    self._fail_job_row(connection, current, exc.code, str(exc), now)
                    continue
                if validation_error is not None:
                    self._fail_job_row(
                        connection,
                        current,
                        validation_error.code,
                        str(validation_error),
                        now,
                    )
                    continue
                lease_id = uuid4().hex
                expires_at = (
                    now_dt + timedelta(seconds=self.lease_seconds)
                ).isoformat()
                updated = connection.execute(
                    """
                    UPDATE voice_profile_jobs
                    SET status = 'leased', worker_id = ?, lease_id = ?, leased_at = ?,
                        lease_expires_at = ?, attempts = attempts + 1, updated_at = ?
                    WHERE job_id = ? AND status = 'queued'
                    """,
                    (
                        worker_id,
                        lease_id,
                        now,
                        expires_at,
                        now,
                        current["job_id"],
                    ),
                )
                if updated.rowcount != 1:
                    continue
                connection.execute(
                    """
                    UPDATE voice_profiles SET status = 'processing', updated_at = ?
                    WHERE profile_id = ? AND status = 'queued'
                    """,
                    (now, current["profile_id"]),
                )
                self.audit(
                    connection,
                    owner_id=str(current["owner_id"]),
                    event="voice_profile_leased",
                    profile_id=str(current["profile_id"]),
                    detail={"worker_id": worker_id, "lease_id": lease_id},
                )
                return _voice_lease_payload(
                    current,
                    lease_id=lease_id,
                    worker_id=worker_id,
                    expires_at=expires_at,
                )
        return None

    @staticmethod
    def _realtime_busy(connection: sqlite3.Connection, worker_id: str) -> bool:
        realtime_schema = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'realtime_sessions'
            """
        ).fetchone()
        if realtime_schema is None:
            return False
        realtime_active = connection.execute(
            """
            SELECT 1 FROM realtime_sessions
            WHERE worker_id = ? AND status IN ('active', 'finalizing')
            """,
            (worker_id,),
        ).fetchone()
        realtime_inference = connection.execute(
            """
            SELECT 1 FROM realtime_operations
            WHERE worker_id = ? AND status IN ('pending', 'leased')
            """,
            (worker_id,),
        ).fetchone()
        return realtime_active is not None or realtime_inference is not None

    def active_worker_leases(
        self, worker_id: str, backend_revision: str | None = None
    ) -> list[dict[str, Any]]:
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.requeue_expired(connection)
            rows = connection.execute(
                """
                SELECT j.*, p.purpose, p.source_json, p.speaker_count,
                       p.target_speaker_id, p.display_name, p.voice_owner
                FROM voice_profile_jobs AS j
                JOIN voice_profiles AS p ON p.profile_id = j.profile_id
                WHERE j.worker_id = ? AND j.status = 'leased'
                  AND j.lease_expires_at > ? AND p.status = 'processing'
                ORDER BY j.leased_at, j.job_id
                """,
                (worker_id, now),
            ).fetchall()
            return [
                _voice_lease_payload(row)
                for row in rows
                if backend_revision is None
                or str(row["backend_revision"]) == backend_revision
            ]

    def require_current_lease(self, worker_id: str, lease_id: str) -> None:
        with self._connect() as connection:
            self.current_lease(connection, worker_id, lease_id)

    def validate_relay_lease(
        self, worker_id: str, lease_id: str, session_id: str
    ) -> None:
        with self._connect() as connection:
            row = self.current_lease(connection, worker_id, lease_id)
            source = json.loads(str(row["source_json"]))
            if (
                VoiceSourceKind.from_source(source) is not VoiceSourceKind.RELAY_UPLOAD
                or source.get("session_id") != session_id
            ):
                raise VoiceProfileLeaseError("lease is not bound to relay session")

    def heartbeat(self, worker_id: str, lease_ids: list[str]) -> list[dict[str, str]]:
        now_dt = self.clock()
        expires_at = (
            now_dt + timedelta(seconds=self.lease_seconds)
        ).isoformat()
        renewed: list[dict[str, str]] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for lease_id in lease_ids:
                row = self.current_lease(connection, worker_id, lease_id)
                connection.execute(
                    """
                    UPDATE voice_profile_jobs SET lease_expires_at = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (expires_at, now_dt.isoformat(), row["job_id"]),
                )
                renewed.append({"lease_id": lease_id, "expires_at": expires_at})
        return renewed


    def fail_profile(
        self,
        worker_id: str,
        lease_id: str,
        *,
        error_code: str,
        message: str,
        retryable: bool,
    ) -> dict[str, Any]:
        error_code = _required_text(error_code, "error_code")
        message = _required_text(message, "message")
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self.current_lease(
                connection, worker_id, lease_id, allow_expired=retryable
            )
            next_status = "queued" if retryable else "failed"
            connection.execute(
                """
                UPDATE voice_profile_jobs
                SET status = ?, worker_id = NULL, lease_id = NULL, leased_at = NULL,
                    lease_expires_at = NULL, error_code = ?, error_message = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (next_status, error_code, message, now, row["job_id"]),
            )
            connection.execute(
                "UPDATE voice_profiles SET status = ?, updated_at = ? WHERE profile_id = ?",
                (next_status, now, row["profile_id"]),
            )
            self.audit(
                connection,
                owner_id=str(row["owner_id"]),
                event="voice_profile_retry_queued" if retryable else "voice_profile_failed",
                profile_id=str(row["profile_id"]),
                detail={"error_code": error_code},
            )
            profile = connection.execute(
                "SELECT * FROM voice_profiles WHERE profile_id = ?",
                (row["profile_id"],),
            ).fetchone()
            if profile is None:
                raise FileNotFoundError("voice profile not found")
            return self.profile_payload(connection, profile)


    def current_lease(
        self,
        connection: sqlite3.Connection,
        worker_id: str,
        lease_id: str,
        *,
        allow_expired: bool = False,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT j.*, p.authorization_id, p.purpose, p.source_json,
                   p.speaker_count, p.target_speaker_id, p.source_sha256
            FROM voice_profile_jobs AS j
            JOIN voice_profiles AS p ON p.profile_id = j.profile_id
            WHERE j.worker_id = ? AND j.lease_id = ? AND j.status = 'leased'
            """,
            (worker_id, lease_id),
        ).fetchone()
        if row is None:
            raise VoiceProfileLeaseError("voice profile lease is not current")
        if (
            not allow_expired
            and datetime.fromisoformat(str(row["lease_expires_at"])) <= self.clock()
        ):
            raise VoiceProfileLeaseError("voice profile lease has expired")
        return row


    def requeue_expired(
        self, connection: sqlite3.Connection, *, now: str | None = None
    ) -> None:
        now = now or self.clock().isoformat()
        rows = connection.execute(
            """
            SELECT profile_id FROM voice_profile_jobs
            WHERE status = 'leased' AND lease_expires_at <= ?
            """,
            (now,),
        ).fetchall()
        for row in rows:
            connection.execute(
                """
                UPDATE voice_profile_jobs SET status = 'queued', worker_id = NULL,
                    lease_id = NULL, leased_at = NULL, lease_expires_at = NULL,
                    error_code = 'lease_expired', error_message = 'Worker lease expired',
                    updated_at = ? WHERE profile_id = ?
                """,
                (now, row["profile_id"]),
            )
            connection.execute(
                "UPDATE voice_profiles SET status = 'queued', updated_at = ? WHERE profile_id = ?",
                (now, row["profile_id"]),
            )

    def _fail_job_row(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        code: str,
        message: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            UPDATE voice_profile_jobs SET status = 'failed', error_code = ?,
                error_message = ?, updated_at = ? WHERE job_id = ?
            """,
            (code, message, now, row["job_id"]),
        )
        connection.execute(
            "UPDATE voice_profiles SET status = 'failed', updated_at = ? WHERE profile_id = ?",
            (now, row["profile_id"]),
        )

def _voice_lease_payload(
    row: sqlite3.Row,
    *,
    lease_id: str | None = None,
    worker_id: str | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    source = json.loads(str(row["source_json"]))
    target_segments = source.pop("_target_segments", [])
    source.pop("_speaker_candidates", None)
    speaker_count = row["speaker_count"]
    target_speaker_id = row["target_speaker_id"]
    input_payload: dict[str, Any] = {
        "profile_id": str(row["profile_id"]),
        "display_name": str(row["display_name"]),
        "voice_owner": str(row["voice_owner"]),
        "purpose": str(row["purpose"]),
        "source": source,
    }
    if speaker_count is None or target_speaker_id is None:
        input_payload["speaker_selection_required"] = True
    else:
        input_payload["speaker"] = {
            "count": int(speaker_count),
            "target_id": str(target_speaker_id),
            "confirmed": True,
            **({"segments": target_segments} if target_segments else {}),
        }
    return {
        "lease_id": lease_id or str(row["lease_id"]),
        "job_id": str(row["job_id"]),
        "profile_id": str(row["profile_id"]),
        "worker_id": worker_id or str(row["worker_id"]),
        "expires_at": expires_at or str(row["lease_expires_at"]),
        "backend_revision": str(row["backend_revision"]),
        "input": input_payload,
    }


def _required_text(value: Any, name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    if len(normalized) > 2048:
        raise ValueError(f"{name} is too long")
    return normalized
