from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
from uuid import uuid4

from .sqlite_connection import connect_sqlite
from .voice_profile_errors import VoiceProfileConflictError


class VoiceLocalFileHandoffStore:
    def __init__(
        self,
        database_path: Path,
        *,
        clock: Callable[[], datetime],
        audit: Callable[..., None],
        capability: str,
        ttl_seconds: int,
    ) -> None:
        self.database_path = database_path
        self.clock = clock
        self.audit = audit
        self.capability = capability
        self.ttl_seconds = ttl_seconds

    def create(
        self,
        *,
        worker_id: str,
        owner_id: str,
        path: str,
        filename: str,
        sha256_digest: str,
        size: int,
    ) -> dict[str, Any]:
        worker_id = _required_text(worker_id, "worker_id")
        owner_id = _required_text(owner_id, "owner_id")
        local_path = Path(_required_text(path, "path"))
        if not local_path.is_absolute():
            raise ValueError("path must be absolute")
        filename = _basename(filename, "filename")
        sha256_digest = _required_text(sha256_digest, "sha256").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256_digest):
            raise ValueError("sha256 must be a SHA-256 digest")
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise ValueError("size must be a positive integer")
        now = self.clock()
        handoff_id = uuid4().hex
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            worker = connection.execute(
                "SELECT capabilities_json FROM media_workers WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            if worker is None:
                raise FileNotFoundError(f"worker not found: {worker_id}")
            if self.capability not in json.loads(str(worker["capabilities_json"])):
                raise ValueError(f"Worker does not declare {self.capability} capability")
            expires_at = (now + timedelta(seconds=self.ttl_seconds)).isoformat()
            connection.execute(
                """
                INSERT INTO voice_local_file_handoffs (
                    handoff_id, worker_id, owner_id, purpose, path, filename,
                    sha256, size_bytes, status, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, 'voice_reference', ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (
                    handoff_id,
                    worker_id,
                    owner_id,
                    str(local_path),
                    filename,
                    sha256_digest,
                    size,
                    expires_at,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            self.audit(
                connection,
                owner_id=owner_id,
                event="voice_local_handoff_created",
                detail={"handoff_id": handoff_id, "worker_id": worker_id},
            )
            row = self._row(connection, worker_id, handoff_id)
        return _payload(row)

    def get(self, worker_id: str, handoff_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            return _payload(self._row(connection, worker_id, handoff_id))

    def cancel(self, worker_id: str, handoff_id: str) -> dict[str, Any]:
        worker_id = _required_text(worker_id, "worker_id")
        handoff_id = _required_text(handoff_id, "handoff_id")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, worker_id, handoff_id)
            status = str(row["status"])
            if status == "cancelled":
                return _payload(row)
            if status != "pending":
                raise VoiceProfileConflictError(
                    "voice_source_unavailable", "voice local-file handoff cannot be cancelled"
                )
            now = self.clock().isoformat()
            connection.execute(
                """
                UPDATE voice_local_file_handoffs
                SET status = 'cancelled', cancelled_at = ?, updated_at = ?
                WHERE handoff_id = ?
                """,
                (now, now, handoff_id),
            )
            self.audit(
                connection,
                owner_id=str(row["owner_id"]),
                event="voice_local_handoff_cancelled",
                detail={"handoff_id": handoff_id, "worker_id": worker_id},
            )
            updated = self._row(connection, worker_id, handoff_id)
        return _payload(updated)

    def consume(
        self,
        connection: sqlite3.Connection,
        *,
        owner_id: str,
        handoff_id: str,
        profile_id: str,
        mixed_audio: bool,
    ) -> dict[str, Any]:
        row = connection.execute(
            "SELECT * FROM voice_local_file_handoffs WHERE handoff_id = ?",
            (handoff_id,),
        ).fetchone()
        if row is None or str(row["owner_id"]) != owner_id:
            raise FileNotFoundError("voice local-file handoff not found")
        if str(row["purpose"]) != "voice_reference":
            raise VoiceProfileConflictError(
                "voice_source_unavailable", "voice local-file handoff has another purpose"
            )
        if str(row["status"]) != "pending":
            raise VoiceProfileConflictError(
                "voice_source_unavailable", "voice local-file handoff was already used"
            )
        if datetime.fromisoformat(str(row["expires_at"])) <= self.clock():
            now = self.clock().isoformat()
            connection.execute(
                """
                UPDATE voice_local_file_handoffs
                SET status = 'expired', updated_at = ? WHERE handoff_id = ?
                """,
                (now, handoff_id),
            )
            self.audit(
                connection,
                owner_id=owner_id,
                event="voice_local_handoff_expired",
                detail={"handoff_id": handoff_id, "worker_id": str(row["worker_id"])},
            )
            raise VoiceProfileConflictError(
                "voice_source_unavailable", "voice local-file handoff has expired"
            )
        now = self.clock().isoformat()
        connection.execute(
            """
            UPDATE voice_local_file_handoffs
            SET status = 'consumed', profile_id = ?, consumed_at = ?, updated_at = ?
            WHERE handoff_id = ? AND status = 'pending'
            """,
            (profile_id, now, now, handoff_id),
        )
        self.audit(
            connection,
            owner_id=owner_id,
            event="voice_local_handoff_consumed",
            profile_id=profile_id,
            detail={"handoff_id": handoff_id, "worker_id": str(row["worker_id"])},
        )
        return {
            "type": "worker_local",
            "handoff_id": handoff_id,
            "worker_id": str(row["worker_id"]),
            "path": str(row["path"]),
            "filename": str(row["filename"]),
            "sha256": str(row["sha256"]),
            "size": int(row["size_bytes"]),
            "mixed_audio": mixed_audio,
        }

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _row(
        connection: sqlite3.Connection, worker_id: str, handoff_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM voice_local_file_handoffs
            WHERE handoff_id = ? AND worker_id = ?
            """,
            (handoff_id, worker_id),
        ).fetchone()
        if row is None:
            raise FileNotFoundError("voice local-file handoff not found")
        return row


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "handoff_id": str(row["handoff_id"]),
        "worker_id": str(row["worker_id"]),
        "owner_id": str(row["owner_id"]),
        "purpose": str(row["purpose"]),
        "filename": str(row["filename"]),
        "sha256": str(row["sha256"]),
        "size": int(row["size_bytes"]),
        "status": str(row["status"]),
        "expires_at": str(row["expires_at"]),
        "created_at": str(row["created_at"]),
    }


def _required_text(value: Any, name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{name} is required")
    return normalized


def _basename(value: Any, name: str) -> str:
    filename = Path(_required_text(value, name)).name
    if not filename or filename in {".", ".."} or len(filename) > 200:
        raise ValueError(f"{name} must name a file")
    return filename
