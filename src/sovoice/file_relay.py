from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
from typing import Any
from uuid import uuid4

from .request_context import ensure_request_correlation_schema, record_resource_correlation
from .sqlite_connection import connect_sqlite


class RelayConflictError(RuntimeError):
    pass


class RelayBindingPendingError(RelayConflictError):
    pass


class RelayBindingMismatchError(RelayConflictError):
    pass


class RelayLeaseExpiredError(RelayConflictError):
    pass


class RelayForbiddenError(RuntimeError):
    pass


RELAY_RECOVERY_TTL_SECONDS = 24 * 60 * 60
MAX_RELAY_UPLOAD_BYTES = 8 * 1024 * 1024 * 1024


class FileRelayStore:
    def __init__(
        self,
        root: Path,
        *,
        max_upload_bytes: int = MAX_RELAY_UPLOAD_BYTES,
        max_chunk_bytes: int = 8 * 1024 * 1024,
        max_inflight_bytes: int | None = None,
        upload_ttl_seconds: int = 24 * 60 * 60,
        grant_ttl_seconds: int = 60,
        recovery_ttl_seconds: int = RELAY_RECOVERY_TTL_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        self.files_dir = self.root / "files"
        self.files_dir.mkdir(mode=0o700, exist_ok=True)
        self.files_dir.chmod(0o700)
        self.database_path = self.root / "relay.sqlite3"
        self.database_path.touch(mode=0o600, exist_ok=True)
        self.database_path.chmod(0o600)
        self.max_upload_bytes = max_upload_bytes
        self.max_chunk_bytes = max_chunk_bytes
        self.max_inflight_bytes = (
            max_upload_bytes * 2
            if max_inflight_bytes is None
            else max_inflight_bytes
        )
        if self.max_inflight_bytes < 1:
            raise ValueError("max_inflight_bytes must be positive")
        self.upload_ttl_seconds = upload_ttl_seconds
        self.grant_ttl_seconds = grant_ttl_seconds
        self.recovery_ttl_seconds = recovery_ttl_seconds
        self.clock = clock or (lambda: datetime.now(UTC))
        self._ensure_schema()
        self._reconcile_storage()

    def create_upload(
        self,
        owner_id: str,
        filename: str,
        total_size: int,
        final_sha256: str | None,
        *,
        chunk_size: int,
        purpose: str = "media_transcribe",
        authorization_id: str | None = None,
    ) -> dict[str, Any]:
        owner_id = _required_text(owner_id, "owner_id")
        filename = Path(str(filename or "")).name
        if not filename:
            raise ValueError("filename must not be empty")
        if total_size < 1 or total_size > self.max_upload_bytes:
            raise ValueError("total size exceeds maximum or is empty")
        if chunk_size < 1 or chunk_size > min(total_size, self.max_chunk_bytes):
            raise ValueError("chunk_size exceeds the per-chunk maximum or total size")
        if final_sha256 is not None:
            _validate_digest(final_sha256)
        purpose = str(purpose or "media_transcribe").strip().lower()
        if purpose not in {"media_transcribe", "voice_reference"}:
            raise ValueError("purpose must be media_transcribe or voice_reference")
        authorization_id = str(authorization_id or "").strip() or None
        if purpose == "voice_reference" and authorization_id is None:
            raise ValueError("voice_reference uploads require authorization_id")
        if purpose == "media_transcribe" and authorization_id is not None:
            raise ValueError("media_transcribe uploads cannot include authorization_id")
        now = self.clock()
        session_id = uuid4().hex
        path = self.relay_path(session_id)
        path.touch(mode=0o600, exist_ok=False)
        path.chmod(0o600)
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                capacity = connection.execute(
                    """
                    SELECT COALESCE(SUM(total_size), 0) AS reserved,
                           COALESCE(SUM(total_size - received_size), 0) AS remaining
                    FROM relay_uploads
                    WHERE status IN (
                        'uploading', 'ready', 'bound', 'recoverable', 'cleanup_pending'
                    )
                    """
                ).fetchone()
                if int(capacity["reserved"]) + total_size > self.max_inflight_bytes:
                    raise RelayConflictError("relay upload capacity is exhausted")
                if int(capacity["remaining"]) + total_size > shutil.disk_usage(self.files_dir).free:
                    raise RelayConflictError("relay upload capacity is exhausted")
                connection.execute(
                    """
                    INSERT INTO relay_uploads (
                        session_id, owner_id, filename, total_size, final_sha256,
                        chunk_size, received_size, next_chunk, chunks_json, status,
                        purpose, authorization_id,
                        created_at, expires_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, '[]', 'uploading', ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        owner_id,
                        filename,
                        total_size,
                        final_sha256 or "",
                        chunk_size,
                        purpose,
                        authorization_id,
                        now.isoformat(),
                        (now + timedelta(seconds=self.upload_ttl_seconds)).isoformat(),
                        now.isoformat(),
                    ),
                )
                self._record_event(connection, session_id, "created")
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return self.get_upload(session_id)

    def append_chunk(
        self,
        session_id: str,
        owner_id: str,
        chunk_number: int,
        data: bytes,
        chunk_sha256: str,
    ) -> dict[str, Any]:
        _validate_digest(chunk_sha256)
        if sha256(data).hexdigest() != chunk_sha256:
            raise ValueError("chunk checksum does not match")
        now = self.clock()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            self._require_owner(row, owner_id)
            self._require_uploading(row, now)
            chunks = json.loads(str(row["chunks_json"]))
            if chunk_number < int(row["next_chunk"]):
                previous = chunks[chunk_number] if 0 <= chunk_number < len(chunks) else None
                if previous == {"sha256": chunk_sha256, "size": len(data)}:
                    result = self._payload(row)
                    result["duplicate"] = True
                    return result
                raise RelayConflictError("duplicate chunk differs from accepted chunk")
            if chunk_number != int(row["next_chunk"]):
                raise RelayConflictError("chunk is out of order")
            received = int(row["received_size"])
            total = int(row["total_size"])
            expected_size = min(int(row["chunk_size"]), total - received)
            if len(data) != expected_size:
                raise ValueError("chunk size does not match declared upload")
            path = self.relay_path(session_id)
            with path.open("r+b") as handle:
                handle.seek(received)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            chunks.append({"sha256": chunk_sha256, "size": len(data)})
            connection.execute(
                """
                UPDATE relay_uploads SET received_size = ?, next_chunk = ?,
                    chunks_json = ?, updated_at = ? WHERE session_id = ?
                """,
                (
                    received + len(data),
                    chunk_number + 1,
                    json.dumps(chunks, sort_keys=True),
                    now.isoformat(),
                    session_id,
                ),
            )
            self._record_event(connection, session_id, "chunk_accepted")
        result = self.get_upload(session_id)
        result["duplicate"] = False
        return result

    def finalize_upload(self, session_id: str, owner_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            self._require_owner(row, owner_id)
            if str(row["status"]) in {"ready", "bound"}:
                return self._payload(row)
            self._require_uploading(row, now)
            if int(row["received_size"]) != int(row["total_size"]):
                raise RelayConflictError("upload is incomplete")
            path = self.relay_path(session_id)
            if path.stat().st_size != int(row["total_size"]):
                raise RelayConflictError("uploaded file size does not match")
            digest = _file_digest(path)
            if row["final_sha256"] and digest != str(row["final_sha256"]):
                raise RelayConflictError("final checksum does not match")
            if not row["final_sha256"]:
                connection.execute(
                    "UPDATE relay_uploads SET final_sha256 = ? WHERE session_id = ?",
                    (digest, session_id),
                )
            connection.execute(
                "UPDATE relay_uploads SET status = 'ready', updated_at = ? WHERE session_id = ?",
                (now.isoformat(), session_id),
            )
            self._record_event(connection, session_id, "finalized")
        return self.get_upload(session_id)

    def cancel_upload(self, session_id: str, owner_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = self._row(connection, session_id)
            self._require_owner(row, owner_id)
            if (
                str(row["status"]) not in {"uploading", "ready"}
                or row["media_id"]
                or row["voice_profile_id"]
            ):
                raise RelayConflictError("bound relay upload cannot be cancelled")
        return self._delete_file_with_status(session_id, "cancelled")

    def mark_bound(self, session_id: str, media_id: str) -> dict[str, Any]:
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            if str(row["purpose"] or "media_transcribe") != "media_transcribe":
                raise RelayConflictError("relay upload is not a media transcription source")
            if str(row["status"]) not in {"ready", "bound"}:
                raise RelayConflictError("relay upload is not ready to bind")
            connection.execute(
                """
                UPDATE relay_uploads
                SET status = 'bound', media_id = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (media_id, now, session_id),
            )
            self._record_event(connection, session_id, "bound")
        return self.get_upload(session_id)

    def mark_voice_bound(self, session_id: str, voice_profile_id: str) -> dict[str, Any]:
        voice_profile_id = _required_text(voice_profile_id, "voice_profile_id")
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            if str(row["purpose"] or "media_transcribe") != "voice_reference":
                raise RelayConflictError("relay upload is not a voice reference")
            if str(row["status"]) not in {"ready", "bound"}:
                raise RelayConflictError("relay upload is not ready to bind")
            existing = str(row["voice_profile_id"] or "")
            if existing and existing != voice_profile_id:
                raise RelayConflictError("relay upload is already bound to another Voice Profile")
            connection.execute(
                """
                UPDATE relay_uploads
                SET status = 'bound', voice_profile_id = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (voice_profile_id, now, session_id),
            )
            if not existing:
                self._record_event(connection, session_id, "voice_bound")
        return self.get_upload(session_id)

    def delete_voice_reference(
        self, session_id: str, owner_id: str, voice_profile_id: str
    ) -> dict[str, Any]:
        with self._connect() as connection:
            row = self._row(connection, session_id)
            self._require_owner(row, owner_id)
            bound_profile_id = str(row["voice_profile_id"] or "")
            if (
                str(row["purpose"] or "media_transcribe") != "voice_reference"
                or (bound_profile_id and bound_profile_id != voice_profile_id)
            ):
                raise FileNotFoundError("voice reference upload not found")
        return self._delete_file_with_status(session_id, "deleted")

    def issue_download_grant(
        self,
        session_id: str,
        worker_id: str,
        lease_id: str,
        *,
        lease_expires_at: str | None = None,
        expected_voice_profile_id: str | None = None,
    ) -> dict[str, Any]:
        worker_id = _required_text(worker_id, "worker_id")
        lease_id = _required_text(lease_id, "lease_id")
        lease_deadline = None
        if lease_expires_at is not None:
            try:
                lease_deadline = datetime.fromisoformat(lease_expires_at)
            except ValueError as exc:
                raise ValueError("lease_expires_at must be an ISO-8601 timestamp") from exc
            if lease_deadline.tzinfo is None or lease_deadline.utcoffset() is None:
                raise ValueError("lease_expires_at must include a timezone")
        now = self.clock()
        token = uuid4().hex + uuid4().hex
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            if (
                str(row["purpose"] or "") == "voice_reference"
                and expected_voice_profile_id is None
            ):
                raise RelayBindingMismatchError(
                    "voice reference grants require the expected Voice Profile"
                )
            if expected_voice_profile_id is not None:
                expected_voice_profile_id = _required_text(
                    expected_voice_profile_id, "expected_voice_profile_id"
                )
                if str(row["purpose"] or "") != "voice_reference":
                    raise RelayBindingMismatchError(
                        "relay upload is not a Voice Profile reference"
                    )
                bound_profile_id = str(row["voice_profile_id"] or "")
                if not bound_profile_id and str(row["status"]) == "ready":
                    raise RelayBindingPendingError(
                        "relay upload Voice Profile binding is pending"
                    )
                if bound_profile_id != expected_voice_profile_id:
                    raise RelayBindingMismatchError(
                        "relay upload is bound to another Voice Profile"
                    )
            if str(row["status"]) not in {"bound", "recoverable"}:
                raise RelayConflictError("relay file is not ready")
            upload_expires_at = datetime.fromisoformat(str(row["expires_at"]))
            recovery_expires_at = (
                datetime.fromisoformat(str(row["recovery_expires_at"]))
                if row["recovery_expires_at"] is not None
                else None
            )
            if upload_expires_at <= now or (
                recovery_expires_at is not None and recovery_expires_at <= now
            ):
                raise RelayConflictError("relay file has expired")
            if lease_deadline is not None and lease_deadline <= now:
                raise RelayLeaseExpiredError("relay grant lease has expired")
            expires_at = now + timedelta(seconds=self.grant_ttl_seconds)
            if lease_deadline is not None:
                expires_at = min(expires_at, lease_deadline)
            recovery_deadlines = [
                now + timedelta(seconds=self.recovery_ttl_seconds),
                upload_expires_at,
            ]
            if recovery_expires_at is not None:
                recovery_deadlines.append(recovery_expires_at)
            recovery_expires_at = min(recovery_deadlines)
            expires_at = min(expires_at, recovery_expires_at)
            insert_now = self.clock()
            if lease_deadline is not None and lease_deadline <= insert_now:
                raise RelayLeaseExpiredError("relay grant lease has expired")
            if expires_at <= insert_now:
                raise RelayLeaseExpiredError("relay grant lease has expired")
            if upload_expires_at <= insert_now or recovery_expires_at <= insert_now:
                raise RelayConflictError("relay file has expired")
            if str(row["recovery_expires_at"] or "") != recovery_expires_at.isoformat():
                connection.execute(
                    """
                    UPDATE relay_uploads SET recovery_expires_at = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (recovery_expires_at.isoformat(), insert_now.isoformat(), session_id),
                )
            connection.execute(
                """
                INSERT INTO relay_grants (
                    token, session_id, worker_id, lease_id, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    token,
                    session_id,
                    worker_id,
                    lease_id,
                    expires_at.isoformat(),
                    insert_now.isoformat(),
                ),
            )
            record_resource_correlation(
                connection, "relay_grant", session_id, insert_now.isoformat()
            )
            event = (
                "retry"
                if str(row["status"]) == "recoverable"
                else "download_grant_created"
            )
            self._record_event(connection, session_id, event)
        return {
            "token": token,
            "expires_at": expires_at.isoformat(),
            "recovery_expires_at": recovery_expires_at.isoformat(),
        }

    def authorize_relay(self, token: str, worker_id: str, lease_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT g.session_id, g.worker_id, g.lease_id,
                       g.expires_at AS expires_at,
                       u.status, u.total_size, u.final_sha256, u.filename,
                       u.purpose, u.media_id, u.voice_profile_id,
                       u.expires_at AS upload_expires_at, u.recovery_expires_at
                FROM relay_grants AS g
                JOIN relay_uploads AS u ON u.session_id = g.session_id
                WHERE g.token = ?
                """,
                (token,),
            ).fetchone()
        if (
            row is None
            or str(row["worker_id"]) != worker_id
            or str(row["lease_id"]) != lease_id
            or datetime.fromisoformat(str(row["expires_at"])) <= now
            or datetime.fromisoformat(str(row["upload_expires_at"])) <= now
            or (
                row["recovery_expires_at"] is not None
                and datetime.fromisoformat(str(row["recovery_expires_at"])) <= now
            )
            or str(row["status"]) not in {"bound", "recoverable"}
        ):
            raise RelayForbiddenError("relay grant is invalid or expired")
        return dict(row)

    def mark_succeeded(self, session_id: str, lease_id: str) -> dict[str, Any]:
        self._require_bound_lease(session_id, lease_id)
        return self._transition_terminal(session_id, "completed")

    def mark_failed(self, session_id: str, lease_id: str) -> dict[str, Any]:
        self._require_bound_lease(session_id, lease_id)
        return self._transition_terminal(session_id, "failed")

    def expire(self) -> list[str]:
        now = self.clock()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT session_id FROM relay_uploads
                WHERE status = 'missing'
                   OR (status IN ('uploading', 'ready', 'bound') AND expires_at <= ?)
                   OR (status = 'recoverable' AND recovery_expires_at <= ?)
                """,
                (now.isoformat(), now.isoformat()),
            ).fetchall()
        expired = [str(row["session_id"]) for row in rows]
        for row in rows:
            self._delete_file_with_status(str(row["session_id"]), "expired")
        self._reconcile_pending_cleanups()
        return expired

    def _reconcile_pending_cleanups(self) -> None:
        with self._connect() as connection:
            cleanup = connection.execute(
                "SELECT session_id FROM relay_uploads WHERE status = 'cleanup_pending'"
            ).fetchall()
        for row in cleanup:
            session_id = str(row["session_id"])
            try:
                self.reconcile_cleanup(session_id)
            except OSError:
                self._audit("cleanup_failed", session_id)

    def _reconcile_storage(self) -> None:
        self._reconcile_pending_cleanups()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT session_id, status FROM relay_uploads"
            ).fetchall()
            known = {str(row["session_id"]): str(row["status"]) for row in rows}
            for path in self.files_dir.glob("*.relay"):
                if not path.is_symlink():
                    path.chmod(0o600)
                session_id = path.stem
                if session_id not in known:
                    self._audit("orphan_file_preserved", session_id)
            for session_id, status in known.items():
                if status in {"deleted", "cancelled", "expired"}:
                    continue
                if not self.relay_path(session_id).is_file():
                    connection.execute(
                        "UPDATE relay_uploads SET status = 'missing', updated_at = ? WHERE session_id = ?",
                        (self.clock().isoformat(), session_id),
                    )
                    self._audit("missing_file_recorded", session_id)

    def _audit(self, event: str, session_id: str) -> None:
        record = json.dumps(
            {"event": event, "session_id": session_id, "at": self.clock().isoformat()},
            sort_keys=True,
        )
        audit_path = self.root / "relay-storage-audit.jsonl"
        audit_path.touch(mode=0o600, exist_ok=True)
        audit_path.chmod(0o600)
        with audit_path.open("a", encoding="utf-8") as handle:
            handle.write(record + "\n")

    def lifecycle_events(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT event_id, session_id, event, created_at
                FROM relay_lifecycle_events
                WHERE session_id = ? ORDER BY event_id
                """,
                (session_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def ready_uploads(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM relay_uploads WHERE status = 'ready' ORDER BY created_at"
            ).fetchall()
        return [self._payload(row) for row in rows]

    def processing_uploads(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM relay_uploads
                WHERE status IN ('bound', 'recoverable')
                ORDER BY created_at
                """
            ).fetchall()
        return [self._payload(row) for row in rows]

    def pending_expired_media_syncs(self) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT session_id FROM relay_uploads
                WHERE status = 'expired' AND media_id IS NOT NULL
                  AND media_expiry_synced_at IS NULL
                ORDER BY updated_at, session_id
                """
            ).fetchall()
        return [str(row["session_id"]) for row in rows]

    def pending_expired_voice_syncs(self) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT session_id FROM relay_uploads
                WHERE status = 'expired' AND purpose = 'voice_reference'
                  AND voice_expiry_synced_at IS NULL
                ORDER BY updated_at, session_id
                """
            ).fetchall()
        return [str(row["session_id"]) for row in rows]

    def mark_voice_expiry_synced(self, session_id: str) -> dict[str, Any]:
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            if (
                str(row["status"]) != "expired"
                or str(row["purpose"] or "media_transcribe") != "voice_reference"
            ):
                raise RelayConflictError("relay is not an expired voice reference upload")
            if row["voice_expiry_synced_at"] is not None:
                return self._payload(row)
            connection.execute(
                """
                UPDATE relay_uploads SET voice_expiry_synced_at = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (now, now, session_id),
            )
            self._record_event(connection, session_id, "voice_expiry_synced")
        return self.get_upload(session_id)

    def mark_media_expiry_synced(self, session_id: str) -> dict[str, Any]:
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            if str(row["status"]) != "expired" or row["media_id"] is None:
                raise RelayConflictError("relay is not an expired media upload")
            if row["media_expiry_synced_at"] is not None:
                return self._payload(row)
            connection.execute(
                """
                UPDATE relay_uploads SET media_expiry_synced_at = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (now, now, session_id),
            )
            self._record_event(connection, session_id, "media_expiry_synced")
        return self.get_upload(session_id)

    def reconcile_terminal(self, session_id: str, terminal_status: str) -> dict[str, Any]:
        if terminal_status in {"completed", "failed"}:
            return self._transition_terminal(session_id, terminal_status)
        return self.get_upload(session_id)

    def _transition_terminal(self, session_id: str, terminal_status: str) -> dict[str, Any]:
        allowed_previous = {
            "completed": {"bound", "recoverable"},
            "failed": {"bound"},
        }
        idempotent_status = {
            "completed": {"cleanup_pending", "deleted"},
            "failed": {"recoverable"},
        }
        if terminal_status not in allowed_previous:
            raise ValueError(f"unsupported relay terminal status: {terminal_status}")

        now = self.clock()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            previous = str(row["status"])
            if previous in idempotent_status[terminal_status]:
                return self._payload(row)
            if previous not in allowed_previous[terminal_status]:
                raise RelayConflictError(
                    f"cannot mark {previous} relay as {terminal_status}"
                )
            if terminal_status == "completed":
                self._record_event(connection, session_id, "completed")
                connection.execute(
                    """
                    UPDATE relay_uploads SET status = 'cleanup_pending',
                        cleanup_target_status = 'deleted', updated_at = ?
                    WHERE session_id = ?
                    """,
                    (now.isoformat(), session_id),
                )
                self._record_event(connection, session_id, "cleanup_pending")
            else:
                recovery_expires_at = now + timedelta(
                    seconds=self.recovery_ttl_seconds
                )
                if row["recovery_expires_at"] is not None:
                    recovery_expires_at = min(
                        recovery_expires_at,
                        datetime.fromisoformat(str(row["recovery_expires_at"])),
                    )
                connection.execute(
                    """
                    UPDATE relay_uploads SET status = 'recoverable',
                        recovery_expires_at = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (
                        recovery_expires_at.isoformat(),
                        now.isoformat(),
                        session_id,
                    ),
                )
                self._record_event(connection, session_id, "recoverable")
        if terminal_status == "completed":
            return self.reconcile_cleanup(session_id)
        return self.get_upload(session_id)

    def reconcile_cleanup(self, session_id: str) -> dict[str, Any]:
        row = self.get_upload(session_id)
        if str(row["status"]) != "cleanup_pending":
            return row
        target_status = str(row.get("cleanup_target_status") or "deleted")
        self.relay_path(session_id).unlink(missing_ok=True)
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._row(connection, session_id)
            if str(current["status"]) != "cleanup_pending":
                return self._payload(current)
            connection.execute("DELETE FROM relay_grants WHERE session_id = ?", (session_id,))
            connection.execute(
                """
                UPDATE relay_uploads SET status = ?, cleanup_target_status = NULL,
                    updated_at = ? WHERE session_id = ?
                """,
                (target_status, now, session_id),
            )
            self._record_event(connection, session_id, target_status)
        return self.get_upload(session_id)

    def supersede_for_media(self, media_id: str, keep_session_id: str) -> None:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT session_id FROM relay_uploads
                WHERE media_id = ? AND session_id != ?
                  AND status IN ('bound', 'recoverable', 'cleanup_pending')
                """,
                (media_id, keep_session_id),
            ).fetchall()
        for row in rows:
            self._delete_file_with_status(str(row["session_id"]), "deleted")

    def get_upload(self, session_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            return self._payload(self._row(connection, session_id))

    def relay_path(self, session_id: str) -> Path:
        if not session_id or any(character not in "0123456789abcdef" for character in session_id):
            raise ValueError("invalid relay session id")
        return self.files_dir / f"{session_id}.relay"

    def _delete_file_with_status(self, session_id: str, status: str) -> dict[str, Any]:
        now = self.clock().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, session_id)
            if str(row["status"]) == status:
                return self._payload(row)
            if str(row["status"]) == "cleanup_pending":
                if str(row["cleanup_target_status"] or "deleted") != status:
                    raise RelayConflictError("relay cleanup already has another terminal status")
            else:
                connection.execute(
                    """
                    UPDATE relay_uploads SET status = 'cleanup_pending',
                        cleanup_target_status = ?, updated_at = ? WHERE session_id = ?
                    """,
                    (status, now, session_id),
                )
                self._record_event(connection, session_id, "cleanup_pending")
        return self.reconcile_cleanup(session_id)

    def _require_bound_lease(self, session_id: str, lease_id: str) -> None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM relay_grants WHERE session_id = ? AND lease_id = ?",
                (session_id, lease_id),
            ).fetchone()
        if row is None:
            raise RelayForbiddenError("lease is not bound to relay session")

    def _require_uploading(self, row: sqlite3.Row, now: datetime) -> None:
        if str(row["status"]) != "uploading":
            raise RelayConflictError("upload session is not active")
        if datetime.fromisoformat(str(row["expires_at"])) <= now:
            raise RelayConflictError("upload session has expired")

    @staticmethod
    def _row(connection: sqlite3.Connection, session_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM relay_uploads WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise FileNotFoundError(f"relay upload not found: {session_id}")
        return row

    @staticmethod
    def _payload(row: sqlite3.Row) -> dict[str, Any]:
        keys = (
            "session_id", "owner_id", "filename", "total_size", "final_sha256", "chunk_size",
            "received_size", "next_chunk", "status", "created_at", "expires_at",
            "recovery_expires_at", "media_id", "cleanup_target_status", "updated_at",
            "media_expiry_synced_at", "purpose", "authorization_id",
            "voice_profile_id", "voice_expiry_synced_at",
        )
        return {key: row[key] for key in keys}

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS relay_uploads (
                    session_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    total_size INTEGER NOT NULL,
                    final_sha256 TEXT NOT NULL,
                    chunk_size INTEGER NOT NULL,
                    received_size INTEGER NOT NULL,
                    next_chunk INTEGER NOT NULL,
                    chunks_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    recovery_expires_at TEXT,
                    media_id TEXT,
                    purpose TEXT NOT NULL DEFAULT 'media_transcribe',
                    authorization_id TEXT,
                    voice_profile_id TEXT,
                    cleanup_target_status TEXT,
                    media_expiry_synced_at TEXT,
                    voice_expiry_synced_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS relay_grants (
                    token TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES relay_uploads(session_id) ON DELETE CASCADE,
                    worker_id TEXT NOT NULL,
                    lease_id TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS relay_lifecycle_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS relay_lifecycle_events_no_update
                BEFORE UPDATE ON relay_lifecycle_events
                BEGIN
                    SELECT RAISE(ABORT, 'relay lifecycle events are append-only');
                END;
                CREATE TRIGGER IF NOT EXISTS relay_lifecycle_events_no_delete
                BEFORE DELETE ON relay_lifecycle_events
                BEGIN
                    SELECT RAISE(ABORT, 'relay lifecycle events are append-only');
                END;
                """
            )
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(relay_uploads)").fetchall()
            }
            if "owner_id" not in columns:
                connection.execute(
                    """
                    ALTER TABLE relay_uploads
                    ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local-loopback-user'
                    """
                )
            ensure_request_correlation_schema(connection)
            if "media_id" not in columns:
                connection.execute("ALTER TABLE relay_uploads ADD COLUMN media_id TEXT")
            if "cleanup_target_status" not in columns:
                connection.execute(
                    "ALTER TABLE relay_uploads ADD COLUMN cleanup_target_status TEXT"
                )
            if "media_expiry_synced_at" not in columns:
                connection.execute(
                    "ALTER TABLE relay_uploads ADD COLUMN media_expiry_synced_at TEXT"
                )
            if "purpose" not in columns:
                connection.execute(
                    "ALTER TABLE relay_uploads ADD COLUMN purpose TEXT NOT NULL DEFAULT 'media_transcribe'"
                )
            if "authorization_id" not in columns:
                connection.execute(
                    "ALTER TABLE relay_uploads ADD COLUMN authorization_id TEXT"
                )
            if "voice_profile_id" not in columns:
                connection.execute(
                    "ALTER TABLE relay_uploads ADD COLUMN voice_profile_id TEXT"
                )
            if "voice_expiry_synced_at" not in columns:
                connection.execute(
                    "ALTER TABLE relay_uploads ADD COLUMN voice_expiry_synced_at TEXT"
                )

    def _record_event(
        self, connection: sqlite3.Connection, session_id: str, event: str
    ) -> None:
        connection.execute(
            """
            INSERT INTO relay_lifecycle_events (session_id, event, created_at)
            VALUES (?, ?, ?)
            """,
            (session_id, event, self.clock().isoformat()),
        )

    @staticmethod
    def _require_owner(row: sqlite3.Row, owner_id: str) -> None:
        if str(row["owner_id"]) != str(owner_id or ""):
            raise FileNotFoundError("relay upload not found")


def _required_text(value: str, name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    return normalized


def _validate_digest(value: str) -> None:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError("checksum must be a lowercase SHA-256 digest")


def _file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()
